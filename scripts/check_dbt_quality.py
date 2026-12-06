"""Contrôles dbt communs au hook local et à GitHub Actions."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml


ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "ingestion/dbt"
EXCEPTIONS = PROJECT / "quality_exceptions.yml"
# Ces identifiants décrivent une provenance ou un service externe, pas une FK dbt.
EXTERNAL_IDS = {
    "allocine_id", "mubi_id", "tmdb_id", "source_mubi_id", "airbyte_raw_id",
    "airbyte_generation_id", "run_id", "source_record_id", "evidence_run_id",
}
CATALOG_RULES = {"column_obsolete", "relation_missing", "key_column"}


def enforcing():
    return os.environ.get("DBT_QUALITY_ENFORCEMENT", "advisory") == "blocking"


def follows_advisory_mode(test):
    return not enforcing() and quality(test).get("follows_enforcement_mode") is True


def issue(rule, resource, detail=""):
    return f"{rule}:{resource}" + (f":{detail}" if detail else "")


def quality(node):
    return node.get("config", {}).get("meta", {}).get("quality", {})


def blocking(test):
    config = test.get("config", {})
    return (
        config.get("enabled", True)
        and (config.get("severity", "error").lower() == "error" or follows_advisory_mode(test))
        and not config.get("where")
        and config.get("limit") is None
        and config.get("error_if", "!= 0").replace(" ", "") in {"!=0", ">0"}
        and config.get("fail_calc", "count(*)").lower().replace(" ", "") == "count(*)"
    )


def column_test(tests, resource, column, kind):
    return any(
        blocking(test)
        and test.get("test_metadata", {}).get("name") == kind
        and test.get("attached_node") == resource
        and test["test_metadata"]["kwargs"].get("column_name") == column
        for test in tests
    )


def unique_test(tests, resource, columns):
    if len(columns) == 1 and column_test(tests, resource, columns[0], "unique"):
        return True
    for test in tests:
        if not blocking(test) or resource not in test.get("depends_on", {}).get("nodes", []):
            continue
        meta = quality(test)
        generic = test.get("test_metadata", {})
        if generic.get("name") == "unique_combination":
            tested = generic["kwargs"].get("columns", [])
        elif meta.get("kind") == "unique_combination" and meta.get("model") == resource:
            tested = meta.get("columns", [])
        else:
            continue
        if set(tested) == set(columns) and len(tested) == len(columns):
            return True
    return False


def manifest_issues(manifest, catalog=None):
    nodes = manifest["nodes"]
    models = {key: node for key, node in nodes.items() if node["resource_type"] == "model"}
    tests = [node for node in nodes.values() if node["resource_type"] == "test"]
    problems = set()
    for resource, model in models.items():
        columns = model.get("columns", {})
        actual_columns = (
            set(catalog.get("nodes", {}).get(resource, {}).get("columns", {}))
            if catalog is not None else set(columns)
        )
        meta = quality(model)
        key = meta.get("primary_key", [])
        if not model.get("description", "").strip():
            problems.add(issue("model_description", resource))
        if not isinstance(key, list) or not key or len(set(key)) != len(key):
            problems.add(issue("primary_key", resource))
            key = []
        else:
            for name in key:
                # La description et la déclaration documentaire sont facultatives.
                # Seul le catalogue permet de vérifier l'existence physique.
                if catalog is not None and name not in actual_columns:
                    problems.add(issue("key_column", resource, name))
                if not column_test(tests, resource, name, "not_null"):
                    # Quelques tests SQL existants contrôlent aussi les NULL.
                    covered = any(
                        blocking(test) and quality(test).get("model") == resource
                        and resource in test.get("depends_on", {}).get("nodes", [])
                        and name in quality(test).get("not_null_columns", [])
                        for test in tests
                    )
                    if not covered:
                        problems.add(issue("key_not_null", resource, name))
            if not unique_test(tests, resource, key):
                problems.add(issue("key_unique", resource, ",".join(key)))
        foreign = meta.get("foreign_keys", {})
        # Les colonnes constituant une clé composite peuvent aussi être des FK.
        candidates = {
            name for name in actual_columns
            if name.endswith("_id") and name not in EXTERNAL_IDS
            and key != [name]
        } | set(foreign)
        for name in candidates:
            spec = foreign.get(name)
            if not isinstance(spec, dict) or not {"model", "column", "nullable"} <= spec.keys():
                problems.add(issue("foreign_key", resource, name))
                continue
            target_id = f"model.{model['package_name']}.{spec['model']}"
            target = models.get(target_id)
            target_columns = (
                catalog.get("nodes", {}).get(target_id, {}).get("columns", {})
                if catalog is not None else None
            )
            if not target or (target_columns is not None and spec["column"] not in target_columns):
                problems.add(issue("foreign_target", resource, name))
                continue
            if not unique_test(tests, target_id, [spec["column"]]):
                problems.add(issue("foreign_target_unique", resource, name))
            if not column_test(tests, target_id, spec["column"], "not_null"):
                problems.add(issue("foreign_target_not_null", resource, name))
            matches = [
                test for test in tests
                if blocking(test) and test.get("attached_node") == resource
                and test.get("test_metadata", {}).get("name") == "relationships"
                and test["test_metadata"]["kwargs"].get("column_name") == name
                and test["test_metadata"]["kwargs"].get("field") == spec["column"]
                and target_id in test.get("depends_on", {}).get("nodes", [])
            ]
            if not matches:
                problems.add(issue("foreign_test", resource, name))
            if not isinstance(spec["nullable"], bool):
                problems.add(issue("foreign_nullable", resource, name))
            elif not spec["nullable"] and not column_test(tests, resource, name, "not_null"):
                problems.add(issue("foreign_not_null", resource, name))
    return problems


def catalog_issues(manifest, catalog):
    if catalog.get("errors"):
        raise ValueError("Le catalogue contient des erreurs PostgreSQL.")
    problems = set()
    for resource, node in manifest["nodes"].items():
        if node["resource_type"] != "model" or node["config"]["materialized"] == "ephemeral":
            continue
        relation = catalog.get("nodes", {}).get(resource)
        if relation is None:
            problems.add(issue("relation_missing", resource))
            continue
        actual = set(relation["columns"])
        declared = set(node.get("columns", {}))
        for name in declared - actual:
            problems.add(issue("column_obsolete", resource, name))
    return problems


def result_issues(manifest, results, policy):
    """Un build partiel, vide ou avec des tests ignorés ne valide pas la CI."""
    if results.get("args", {}).get("which") != "build":
        raise ValueError("Les résultats doivent provenir de dbt build.")
    if manifest["metadata"]["invocation_id"] != results["metadata"]["invocation_id"]:
        raise ValueError("Manifest et résultats proviennent d'invocations différentes.")
    actual = {result["unique_id"]: result for result in results.get("results", [])}
    problems = set()
    warnings = policy.get("allowed_warnings", {})
    for resource, node in manifest["nodes"].items():
        if node["resource_type"] not in {"model", "seed", "test"}:
            continue
        if node["config"].get("materialized") == "ephemeral":
            continue
        result = actual.get(resource)
        accepted = {"pass", "success"}
        if resource in warnings or follows_advisory_mode(node):
            accepted.add("warn")
        if result is None or result["status"] not in accepted:
            problems.add(issue("build_result", resource))
    return problems


def check_policy(manifest, problems, policy, with_catalog=False, today=None):
    today = today or date.today()
    errors = []
    exceptions = policy.get("exceptions", {})
    for name in ("owner", "expires_on"):
        if not policy.get(name):
            errors.append(f"Exceptions : champ {name} obligatoire.")
    expires = date.fromisoformat(str(policy["expires_on"]))
    if expires < today and exceptions:
        errors.append(f"Exceptions expirées depuis {expires}.")
    for identifier, reason in exceptions.items():
        if not reason or not isinstance(reason, str):
            errors.append(f"Exception sans motif : {identifier}")
        if "*" in identifier:
            errors.append(f"Exception globale interdite : {identifier}")
        if identifier.split(":", 1)[0] in CATALOG_RULES and not with_catalog:
            continue
        if identifier not in problems:
            errors.append(f"Exception obsolète à retirer : {identifier}")
    errors.extend(f"Écart non exempté : {item}" for item in sorted(problems - exceptions.keys()))
    nodes = manifest["nodes"]
    for resource, node in nodes.items():
        if node["resource_type"] != "test":
            continue
        config = node["config"]
        if config.get("severity", "error").lower() == "warn":
            if resource not in policy.get("allowed_warnings", {}) and not follows_advisory_mode(node):
                errors.append(f"Nouvel avertissement interdit : {resource}")
        elif not blocking(node):
            errors.append(f"Test bloquant affaibli : {resource}")
    for resource in policy.get("allowed_warnings", {}):
        if resource not in nodes:
            errors.append(f"Avertissement supprimé : {resource}")
    # Empêche de supprimer silencieusement les contrôles historiques.
    for resource in policy.get("required_tests", []):
        if resource not in nodes:
            errors.append(f"Test existant supprimé : {resource}")
    for resource in manifest.get("disabled", {}):
        if resource.startswith(("model.", "test.")):
            errors.append(f"Modèle ou test désactivé : {resource}")
    return errors


def check_baseline(policy, ref):
    """Après la première activation, la liste des exceptions ne peut que diminuer."""
    subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=ROOT,
        check=True, capture_output=True,
    )
    path = EXCEPTIONS.relative_to(ROOT).as_posix()
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}:{path}"], cwd=ROOT, capture_output=True,
    )
    if exists.returncode:
        # Première introduction : la revue porte sur la liste initiale.
        return []
    previous = yaml.safe_load(subprocess.check_output(["git", "show", f"{ref}:{path}"], cwd=ROOT))
    errors = []
    added = set(policy.get("exceptions", {})) - set(previous.get("exceptions", {}))
    errors.extend(f"Nouvelle exception interdite : {item}" for item in sorted(added))
    if str(policy["expires_on"]) > str(previous["expires_on"]):
        errors.append("Prolongation des exceptions interdite dans une PR de développement.")
    if policy.get("allowed_warnings") != previous.get("allowed_warnings"):
        errors.append("La liste des avertissements existants ne doit pas être élargie ou modifiée.")
    removed = set(previous.get("required_tests", [])) - set(policy.get("required_tests", []))
    errors.extend(f"Protection de test retirée : {item}" for item in sorted(removed))
    return errors


def parse_project(directory):
    env = dict(os.environ)
    env.update(
        POSTGRES_HOST="127.0.0.1", POSTGRES_PORT="1", POSTGRES_DB="quality_parse",
        DBT_USER_POSTGRES_PASSWORD="unused", DBT_SEND_ANONYMOUS_USAGE_STATS="false",
    )
    # Utiliser l'environnement du hook, pas un exécutable dbt global potentiellement différent.
    executable = str(Path(sys.executable).parent / "dbt")
    subprocess.run(
        [executable, "parse", "--no-partial-parse", "--project-dir", str(PROJECT),
         "--profiles-dir", str(PROJECT / "profiles"), "--target-path", str(directory / "target"),
         "--log-path", str(directory / "logs")], env=env, cwd=ROOT, check=True,
    )
    return json.loads((directory / "target/manifest.json").read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, help="Sans argument, exécute un parse temporaire.")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--run-results", type=Path)
    parser.add_argument("--base-ref", help="Référence Git de base de la PR.")
    args = parser.parse_args()
    mode = os.environ.get("DBT_QUALITY_ENFORCEMENT", "advisory")
    if mode not in {"advisory", "blocking"}:
        print("DBT_QUALITY_ENFORCEMENT doit valoir advisory ou blocking.", file=sys.stderr)
        return 1
    try:
        policy = yaml.safe_load(EXCEPTIONS.read_text())
        with tempfile.TemporaryDirectory(prefix="ric-dbt-quality-") as temporary:
            manifest = (
                json.loads(args.manifest.read_text()) if args.manifest
                else parse_project(Path(temporary))
            )
        catalog = json.loads(args.catalog.read_text()) if args.catalog else None
        problems = manifest_issues(manifest, catalog)
        if catalog is not None:
            problems |= catalog_issues(manifest, catalog)
        errors = check_policy(manifest, problems, policy, bool(args.catalog))
        if args.run_results:
            errors.extend(sorted(result_issues(manifest, json.loads(args.run_results.read_text()), policy)))
        if args.base_ref:
            errors.extend(check_baseline(policy, args.base_ref))
        for error in errors:
            print(error if enforcing() else f"AVERTISSEMENT : {error}", file=sys.stderr)
        if errors:
            return 1 if enforcing() else 0
        print(f"Qualité dbt ({mode}) : OK ; {len(problems)} écarts existants exemptés jusqu'au {policy['expires_on']}.")
        return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError) as error:
        print(f"Contrôle dbt impossible ({mode}) : {error}", file=sys.stderr)
        return 1 if enforcing() else 0


if __name__ == "__main__":
    raise SystemExit(main())
