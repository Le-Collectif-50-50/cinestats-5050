"""Régressions des règles bloquantes : éviter les validations trompeuses."""

import copy
from datetime import date
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("check_dbt_quality", ROOT / "scripts/check_dbt_quality.py")
quality = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(quality)
PUBLICATION_SPEC = importlib.util.spec_from_file_location("require_dbt_ci", ROOT / "scripts/require_dbt_ci.py")
publication = importlib.util.module_from_spec(PUBLICATION_SPEC)
PUBLICATION_SPEC.loader.exec_module(publication)
MODEL = "model.ric.example"


def model(name="example", columns=("id",)):
    return {
        "unique_id": f"model.ric.{name}", "name": name, "package_name": "ric",
        "resource_type": "model", "description": "Modèle documenté.",
        "columns": {column: {"description": "Colonne documentée."} for column in columns},
        "config": {"materialized": "table", "meta": {"quality": {"primary_key": [columns[0]]}}},
    }


def test_node(name, column="id", resource=MODEL, **kwargs):
    return {
        "unique_id": f"test.ric.{name}_{column}", "resource_type": "test",
        "attached_node": resource, "depends_on": {"nodes": [resource]},
        "config": {"severity": "ERROR", "error_if": "!= 0", "fail_calc": "count(*)"},
        "test_metadata": {"name": name, "kwargs": {"column_name": column, **kwargs}},
    }


def manifest():
    tests = [test_node("not_null"), test_node("unique")]
    return {
        "metadata": {"invocation_id": "build-1"},
        "nodes": {MODEL: model(), **{test["unique_id"]: test for test in tests}},
    }


def policy():
    return {
        "version": 1, "owner": "Joel Teixeira", "expires_on": "2027-01-31",
        "exceptions": {}, "allowed_warnings": {},
        "required_tests": ["test.ric.not_null_id", "test.ric.unique_id"],
    }


class DbtQualityTests(unittest.TestCase):
    def test_valid_documented_primary_key(self):
        self.assertEqual(quality.manifest_issues(manifest()), set())

    def test_findings_warn_by_default_and_fail_only_in_blocking_mode(self):
        data = manifest()
        data["nodes"][MODEL]["description"] = ""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            (path / "manifest.json").write_text(json.dumps(data))
            (path / "policy.yml").write_text(yaml.safe_dump(policy()))
            for mode, expected in (("advisory", 0), ("blocking", 1)):
                with patch.dict(os.environ, {"DBT_QUALITY_ENFORCEMENT": mode}), patch.object(
                    quality, "EXCEPTIONS", path / "policy.yml",
                ), patch.object(quality.sys, "argv", ["quality", "--manifest", str(path / "manifest.json")]), patch(
                    "sys.stderr", new_callable=io.StringIO,
                ) as errors:
                    self.assertEqual(quality.main(), expected)
                    self.assertIn("model_description", errors.getvalue())

    def test_only_explicitly_transitional_tests_follow_observation_mode(self):
        node = test_node("relationships")
        node["config"]["severity"] = "warn"
        with patch.dict(os.environ, {"DBT_QUALITY_ENFORCEMENT": "advisory"}):
            self.assertFalse(quality.blocking(node))
            node["config"]["meta"] = {"quality": {"follows_enforcement_mode": True}}
            self.assertTrue(quality.blocking(node))
        with patch.dict(os.environ, {"DBT_QUALITY_ENFORCEMENT": "blocking"}):
            self.assertFalse(quality.blocking(node))

    def test_column_descriptions_are_optional(self):
        data = manifest()
        data["nodes"][MODEL]["columns"] = {"id": {}, "value": {"description": " "}}
        self.assertEqual(quality.manifest_issues(data), set())

    def test_column_annotations_are_optional_but_physical_key_must_exist(self):
        data = manifest()
        data["nodes"][MODEL]["columns"] = {}
        self.assertEqual(quality.manifest_issues(data), set())
        catalog = {"nodes": {MODEL: {"columns": {"id": {}, "value": {}}}}}
        self.assertEqual(quality.manifest_issues(data, catalog), set())
        catalog["nodes"][MODEL]["columns"] = {}
        self.assertIn(f"key_column:{MODEL}:id", quality.manifest_issues(data, catalog))

    def test_catalog_enforces_relations_even_without_column_annotations(self):
        catalog = {"nodes": {MODEL: {"columns": {"id": {}, "parent_id": {}}}}}
        self.assertIn(f"foreign_key:{MODEL}:parent_id", quality.manifest_issues(manifest(), catalog))

    def test_description_and_key_are_required_on_new_model(self):
        data = manifest()
        data["nodes"][MODEL]["description"] = " "
        data["nodes"][MODEL]["config"]["meta"] = {}
        problems = quality.manifest_issues(data)
        self.assertIn(f"model_description:{MODEL}", problems)
        self.assertIn(f"primary_key:{MODEL}", problems)

    def test_nullable_or_nonunique_key_blocks(self):
        for kind in ("unique", "not_null"):
            data = manifest()
            del data["nodes"][f"test.ric.{kind}_id"]
            self.assertTrue(quality.manifest_issues(data))

    def test_warning_or_filtered_test_does_not_cover_key(self):
        for config in ({"severity": "warn"}, {"where": "id is not null"}, {"limit": 1},
                       {"error_if": "> 10"}, {"fail_calc": "0"}, {"enabled": False}):
            data = manifest()
            data["nodes"]["test.ric.unique_id"]["config"].update(config)
            self.assertIn(f"key_unique:{MODEL}:id", quality.manifest_issues(data))

    def test_composite_key_checks_every_component_and_tuple(self):
        data = manifest()
        data["nodes"][MODEL] = model(columns=("left_code", "right_code"))
        data["nodes"][MODEL]["config"]["meta"]["quality"]["primary_key"] = ["left_code", "right_code"]
        for column in ("left_code", "right_code"):
            node = test_node("not_null", column)
            data["nodes"][node["unique_id"]] = node
        node = test_node("unique_combination", columns=["left_code", "right_code"])
        data["nodes"][node["unique_id"]] = node
        self.assertEqual(quality.manifest_issues(data), set())
        del data["nodes"]["test.ric.not_null_right_code"]
        self.assertIn(f"key_not_null:{MODEL}:right_code", quality.manifest_issues(data))

    def test_existing_singular_composite_test_requires_explicit_metadata(self):
        node = test_node("unique_combination", columns=["id", "code"])
        del node["test_metadata"]
        self.assertFalse(quality.unique_test([node], MODEL, ["id", "code"]))
        node["config"]["meta"] = {"quality": {
            "kind": "unique_combination", "model": MODEL, "columns": ["code", "id"],
        }}
        self.assertTrue(quality.unique_test([node], MODEL, ["id", "code"]))

    def test_foreign_key_requires_declared_reference_and_test(self):
        data = manifest()
        data["nodes"][MODEL]["columns"]["parent_id"] = {"description": "Référence."}
        self.assertIn(f"foreign_key:{MODEL}:parent_id", quality.manifest_issues(data))
        data["nodes"][MODEL]["config"]["meta"]["quality"]["foreign_keys"] = {
            "parent_id": {"model": "parent", "column": "id", "nullable": False},
        }
        data["nodes"]["model.ric.parent"] = model("parent")
        for kind in ("unique", "not_null"):
            node = test_node(kind, resource="model.ric.parent")
            data["nodes"][node["unique_id"] + "_parent"] = node
        node = test_node("not_null", "parent_id")
        data["nodes"][node["unique_id"]] = node
        node = test_node("relationships", "parent_id", field="id")
        node["depends_on"]["nodes"].append("model.ric.parent")
        data["nodes"][node["unique_id"]] = node
        self.assertEqual(quality.manifest_issues(data), set())
        node["test_metadata"]["kwargs"]["field"] = "wrong"
        self.assertIn(f"foreign_test:{MODEL}:parent_id", quality.manifest_issues(data))

    def test_catalog_allows_undocumented_columns_but_rejects_stale_annotations(self):
        data = manifest()
        data["nodes"][MODEL]["columns"]["obsolete"] = {"description": "Ancienne colonne."}
        catalog = {"nodes": {MODEL: {"columns": {"id": {}, "new_column": {}}}}}
        self.assertEqual(quality.catalog_issues(data, catalog), {f"column_obsolete:{MODEL}:obsolete"})

    def test_missing_relation_and_catalog_errors_fail_closed(self):
        self.assertEqual(quality.catalog_issues(manifest(), {"nodes": {}}), {f"relation_missing:{MODEL}"})
        with self.assertRaises(ValueError):
            quality.catalog_issues(manifest(), {"errors": ["permission denied"]})

    def test_exception_is_exact_expires_and_must_be_removed_when_fixed(self):
        data = policy()
        old = f"foreign_key:{MODEL}:old"
        data["exceptions"][old] = "Référence existante à qualifier."
        errors = quality.check_policy(manifest(), {old, f"foreign_key:{MODEL}:new"}, data,
                                      today=date(2026, 12, 6))
        self.assertEqual(len(errors), 1)
        self.assertIn(":new", errors[0])
        self.assertTrue(quality.check_policy(manifest(), set(), data, today=date(2026, 12, 6)))
        self.assertTrue(quality.check_policy(manifest(), {old}, data, today=date(2027, 2, 1)))

    def test_catalog_exceptions_are_checked_only_with_catalog(self):
        data = policy()
        data["exceptions"][f"column_obsolete:{MODEL}:old"] = "Ancienne annotation à retirer."
        self.assertEqual(quality.check_policy(manifest(), set(), data, today=date(2026, 12, 6)), [])
        self.assertTrue(quality.check_policy(manifest(), set(), data, with_catalog=True,
                                            today=date(2026, 12, 6)))

    def test_removing_disabling_or_downgrading_existing_tests_blocks(self):
        data = manifest()
        del data["nodes"]["test.ric.unique_id"]
        self.assertTrue(quality.check_policy(data, set(), policy(), today=date(2026, 12, 6)))
        data = manifest()
        data["nodes"]["test.ric.unique_id"]["config"]["severity"] = "warn"
        self.assertTrue(quality.check_policy(data, set(), policy(), today=date(2026, 12, 6)))

    def test_results_require_full_successful_build(self):
        data = manifest()
        results = {
            "metadata": {"invocation_id": "build-1"}, "args": {"which": "build"},
            "results": [{"unique_id": key, "status": "pass"} for key in data["nodes"]],
        }
        self.assertEqual(quality.result_issues(data, results, policy()), set())
        for status in ("skipped", "fail", "error", "warn"):
            results["results"][0]["status"] = status
            self.assertTrue(quality.result_issues(data, results, policy()))
        results["results"].clear()
        self.assertTrue(quality.result_issues(data, results, policy()))

    def test_test_only_or_other_invocation_cannot_validate_build(self):
        for args, invocation in (("test", "build-1"), ("build", "different")):
            with self.assertRaises(ValueError):
                quality.result_issues(manifest(), {
                    "args": {"which": args}, "metadata": {"invocation_id": invocation},
                }, policy())

    def test_pr_cannot_add_exceptions_extend_expiry_or_remove_test_protection(self):
        previous = policy()
        updated = copy.deepcopy(previous)
        updated["expires_on"] = "2027-02-01"
        updated["exceptions"][f"primary_key:{MODEL}"] = "Nouvelle dette."
        updated["required_tests"] = []
        with patch.object(quality.subprocess, "run") as exists, patch.object(
            quality.subprocess, "check_output", return_value=yaml.safe_dump(previous).encode(),
        ):
            exists.return_value.returncode = 0
            self.assertEqual(len(quality.check_baseline(updated, "base")), 4)


class DbtPublicationTests(unittest.TestCase):
    sha = "a" * 40

    def check(self, identifier=10, conclusion="success"):
        return {
            "id": identifier, "name": "dbt-quality", "app": {"slug": "github-actions"},
            "status": "completed", "conclusion": conclusion, "html_url": "https://example.invalid/check",
            "details_url": "https://github.com/example/repo/actions/runs/123/job/456",
        }

    def workflow(self):
        return {
            "head_sha": self.sha, "path": ".github/workflows/dbt-lineage.yml",
            "event": "push", "head_branch": "main",
        }

    def test_observation_mode_does_not_require_github_status_or_authentication(self):
        with patch.dict(os.environ, {"DBT_QUALITY_ENFORCEMENT": "advisory"}), patch.object(
            publication.sys, "argv", ["require_dbt_ci", self.sha],
        ), patch.object(publication, "api") as api, patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(publication.main(), 0)
            api.assert_not_called()

    def test_blocking_mode_refuses_deployment_without_successful_status(self):
        with patch.dict(os.environ, {"DBT_QUALITY_ENFORCEMENT": "blocking"}), patch.object(
            publication.sys, "argv", ["require_dbt_ci", self.sha],
        ), patch.object(publication, "api", return_value={"check_runs": []}), patch(
            "sys.stderr", new_callable=io.StringIO,
        ):
            self.assertEqual(publication.main(), 1)

    def test_only_exact_sha_from_main_workflow_allows_publication(self):
        with patch.object(publication, "api", side_effect=[{"check_runs": [self.check()]}, self.workflow()]):
            self.assertEqual(publication.require_success(self.sha), "https://example.invalid/check")

    def test_no_check_or_latest_failed_attempt_blocks_publication(self):
        for checks in ([], [self.check(), self.check(11, "failure")]):
            with patch.object(publication, "api", return_value={"check_runs": checks}), self.assertRaises(ValueError):
                publication.require_success(self.sha)

    def test_unrelated_workflow_pr_or_other_sha_cannot_approve_publication(self):
        for changed in ({"path": "another.yml"}, {"head_sha": "b" * 40},
                        {"event": "pull_request"}, {"head_branch": "other"}):
            workflow = {**self.workflow(), **changed}
            with patch.object(publication, "api", side_effect=[{"check_runs": [self.check()]}, workflow]):
                with self.assertRaises(ValueError):
                    publication.require_success(self.sha)

    def test_check_from_another_app_cannot_approve_publication(self):
        check = self.check()
        check["app"] = {"slug": "other"}
        with patch.object(publication, "api", return_value={"check_runs": [check]}), self.assertRaises(ValueError):
            publication.require_success(self.sha)


class LineagePromotionTests(unittest.TestCase):
    """Exécute le garde-fou Bash réel, avec Git simulé : aucun commit ni push."""

    def promote(self, changed="docs/dbt-lineage.md", parent="main", document="valid"):
        workflow = yaml.safe_load((ROOT / ".github/workflows/dbt-lineage.yml").read_text())
        script = workflow["jobs"]["promote"]["steps"][-1]["run"]
        fake_git = r'''
git() {
  case "$*" in
    'fetch origin main') return 0 ;;
    'diff --name-only HEAD^ HEAD') printf '%s\n' "$TEST_CHANGED" ;;
    'rev-parse HEAD^') printf '%s\n' "$TEST_PARENT" ;;
    'rev-parse origin/main') printf 'main\n' ;;
    'push origin HEAD:refs/heads/main') printf 'PROMOTED\n' ;;
    *) return 99 ;;
  esac
}
'''
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            (path / "docs").mkdir()
            (path / "lineage").mkdir()
            (path / "docs/dbt-lineage.md").write_text(document)
            (path / "lineage/README.md").write_text("valid")
            return subprocess.run(
                ["bash", "-euo", "pipefail", "-c", fake_git + script], cwd=path,
                env={**os.environ, "VALIDATION_BRANCH": "automation/dbt-lineage-123-1",
                     "RUNNER_TEMP": temporary, "GITHUB_STEP_SUMMARY": str(path / "summary"),
                     "TEST_CHANGED": changed, "TEST_PARENT": parent},
                text=True, capture_output=True, check=False,
            )

    def test_exact_documentary_commit_is_promoted_without_new_commit(self):
        result = self.promote()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PROMOTED", result.stdout)

    def test_code_changes_or_different_document_are_never_promoted(self):
        for kwargs in ({"changed": "ingestion/dbt/models/new.sql"}, {"document": "tampered"}):
            result = self.promote(**kwargs)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("PROMOTED", result.stdout)

    def test_stale_parent_is_not_promoted(self):
        result = self.promote(parent="old-main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("PROMOTED", result.stdout)

    def test_quality_status_is_informative_until_blocking_mode_is_enabled(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/dbt-lineage.yml").read_text())
        script = workflow["jobs"]["quality"]["steps"][-1]["run"]
        for mode, expected in (("advisory", 0), ("blocking", 1)):
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                env={**os.environ, "DBT_QUALITY_ENFORCEMENT": mode,
                     "STATIC_RESULT": "success", "BUILD_RESULT": "failure"},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
