#!/usr/bin/env python3
"""Compléter les descriptions Metabase vides depuis un manifest dbt (simulation par défaut)."""

import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[2]


class NoRedirect(HTTPRedirectHandler):
    """Ne jamais transmettre la clé API à une destination de redirection."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_api(url, key):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "METABASE_URL doit être une URL HTTP(S) sans identifiants, paramètres ou fragment"
        )
    opener = build_opener(NoRedirect())

    def api(method, path, data=None):
        request = Request(
            url.rstrip("/") + "/api/" + path,
            method=method,
            headers={"X-API-Key": key, "Content-Type": "application/json"},
            data=json.dumps(data).encode() if data is not None else None,
        )
        try:
            with opener.open(request, timeout=60) as response:
                body = response.read()
                return json.loads(body) if body else None
        except HTTPError as error:
            # Ni corps de réponse, ni URL, ni en-têtes dans les erreurs.
            raise ValueError(f"Metabase : {method} {path}, HTTP {error.code}") from None
        except URLError:
            raise ValueError("Metabase inaccessible (réseau ou TLS)") from None

    return api


def empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


def synchronize(
    manifest, api, database_name="cinestats-ops-db", table_filter=None, apply=False, emit=print
):
    """Correspondances exactes PostgreSQL ; seuls les champs description sont écrits."""
    databases = api("GET", "database")["data"]
    matches = [db for db in databases if db["name"] == database_name]
    if len(matches) != 1:
        raise ValueError("Connexion Metabase absente ou ambiguë")
    database_id = matches[0]["id"]
    database = api("GET", f"database/{database_id}")
    if database.get("engine") != "postgres":
        raise ValueError("Connexion PostgreSQL requise pour vérifier la base cible")
    dbname = (database.get("details") or {}).get("dbname")
    if not dbname:
        # Les clés Operations peuvent interroger la base sans voir ses paramètres.
        # Cette requête fixe ne modifie aucune donnée et ne lit aucune table métier.
        result = api(
            "POST",
            "dataset",
            {
                "database": database_id,
                "type": "native",
                "native": {"query": "SELECT current_database() AS database_name"},
                "parameters": [],
            },
        )
        rows = result.get("data", {}).get("rows", [])
        if (
            result.get("status") != "completed"
            or len(rows) != 1
            or len(rows[0]) != 1
            or not isinstance(rows[0][0], str)
            or not rows[0][0]
        ):
            raise ValueError("Impossible de vérifier la base physique via current_database()")
        dbname = rows[0][0]

    metadata = api("GET", f"database/{database_id}/metadata?include_hidden=true")
    tables = defaultdict(list)
    for table in metadata["tables"]:
        if table.get("active", True) and table.get("db_id", database_id) == database_id:
            tables[(table.get("schema"), table["name"])].append(table)

    relations = defaultdict(list)
    for section in ("nodes", "sources"):
        for node in manifest.get(section, {}).values():
            kind = node.get("resource_type")
            if kind not in {"model", "source"}:
                continue
            if kind == "model" and node.get("config", {}).get("materialized") == "ephemeral":
                continue
            physical = (
                node.get("identifier") if kind == "source" else node.get("alias")
            ) or node["name"]
            if table_filter and table_filter != f"{node.get('schema')}.{physical}":
                continue
            relations[(node.get("database"), node.get("schema"), physical)].append(node)

    counts = Counter()
    planned = []

    def report(status, label, detail=""):
        counts[status] += 1
        emit(f"{status}: {label}" + (f" — {detail}" if detail else ""))

    def consider(description, candidates, path, label, problem=None):
        if empty(description):
            report("ignoree_vide_dbt", label)
        elif problem:
            report(problem, label)
        elif len(candidates) != 1:
            report("ambigue" if candidates else "introuvable", label)
        elif not empty(candidates[0].get("description")):
            report("preservee", label)
        else:
            planned.append((f"{path}/{candidates[0]['id']}", description, label))

    if table_filter and not relations:
        report("introuvable", table_filter, "aucun modèle ou source dbt physique sélectionné")
    for (node_db, schema, physical), nodes in sorted(
        relations.items(), key=lambda item: str(item[0])
    ):
        label = f"{node_db}.{schema}.{physical}"
        candidates = tables[(schema, physical)] if node_db == dbname else []
        problem = None
        if node_db != dbname:
            problem = "ignoree_autre_base"
        elif len(nodes) > 1 or len(candidates) > 1:
            problem = "ambigue"
        elif not candidates:
            problem = "introuvable"
        for node in nodes:
            consider(node.get("description"), candidates, "table", label, problem)
            fields = defaultdict(list)
            if not problem:
                for field in candidates[0].get("fields", []):
                    if field.get("active", True):
                        fields[field["name"]].append(field)
            for name, column in node.get("columns", {}).items():
                name = column.get("name") or name
                consider(
                    column.get("description"), fields[name], "field", f"{label}.{name}", problem
                )

    for path, description, label in planned:
        if apply:
            # Relecture pour préserver aussi les descriptions ajoutées depuis le snapshot.
            current = api("GET", path)
            if not empty(current.get("description")):
                report("preservee", label)
                continue
            api("PUT", path, {"description": description})
        report(
            "ajoutee" if apply else "a_ajouter",
            label,
            json.dumps(description, ensure_ascii=False),
        )
    emit(
        "Récapitulatif ("
        + ("application" if apply else "dry-run")
        + "): "
        + json.dumps(dict(sorted(counts.items())), ensure_ascii=False)
    )
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest", type=Path, default=ROOT / "ingestion/dbt/target/manifest.json"
    )
    parser.add_argument("--database-name", default="cinestats-ops-db")
    parser.add_argument("--table", help="Nom physique exact schema.table, alias dbt compris")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Remplir uniquement les descriptions Metabase vides",
    )
    args = parser.parse_args(argv)
    url = os.environ.get("METABASE_URL") or os.environ.get("METABASE_SITE_URL")
    key = os.environ.get("METABASE_API_KEY")
    if not url or not key:
        parser.error("METABASE_URL (ou METABASE_SITE_URL) et METABASE_API_KEY requis")
    if args.table and (
        "." not in args.table or any(not part for part in args.table.split(".", 1))
    ):
        parser.error("--table doit être schema.table")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    synchronize(manifest, make_api(url, key), args.database_name, args.table, args.apply)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError):
            raise SystemExit(str(error)) from None
        raise SystemExit("Impossible de lire le manifest JSON ; vérifier --manifest") from None
