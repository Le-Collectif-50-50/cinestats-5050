"""Contrats de synchronisation des descriptions, sans réseau ni secrets réels."""

from copy import deepcopy
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "metabase_descriptions", ROOT / "infra/data/metabase-dbt-descriptions.py"
)
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def node(schema="staging", physical="films", database="cinema", **kwargs):
    return dict(
        resource_type="model",
        name="logical_name",
        alias=physical,
        database=database,
        schema=schema,
        description="Films documentés",
        columns={"visa": {"name": "visa", "description": "Visa CNC"}},
        **kwargs,
    )


def table(identifier=10, schema="staging", name="films", description=None):
    return dict(
        id=identifier,
        db_id=3,
        schema=schema,
        name=name,
        description=description,
        fields=[dict(id=identifier * 10, name="visa", description=None)],
    )


class FakeAPI:
    def __init__(self, tables):
        self.tables = tables
        self.calls = []
        self.databases = [dict(id=3, name="cinestats-ops-db")]
        self.database = dict(engine="postgres", details={"dbname": "cinema"})

    def __call__(self, method, path, data=None):
        self.calls.append((method, path, data))
        if path == "database":
            return {"data": deepcopy(self.databases)}
        if path == "database/3":
            return deepcopy(self.database)
        if path == "dataset":
            return {"status": "failed"}
        if path == "database/3/metadata?include_hidden=true":
            return {"tables": deepcopy(self.tables)}
        kind, identifier = path.split("/")
        items = (
            self.tables if kind == "table" else [f for t in self.tables for f in t["fields"]]
        )
        item = next(item for item in items if item["id"] == int(identifier))
        if method == "PUT":
            assert set(data) == {"description"}
            item.update(data)
        return deepcopy(item)

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET" and call[1] != "dataset"]


class DescriptionTests(unittest.TestCase):
    def run_sync(self, nodes=None, tables=None, sources=None, **options):
        self.api = FakeAPI(tables if tables is not None else [table()])
        self.output = []
        manifest = {
            "nodes": nodes if nodes is not None else {"model.one": node()},
            "sources": sources or {},
        }
        counts = sync.synchronize(manifest, self.api, emit=self.output.append, **options)
        return counts

    def test_alias_and_default_dry_run(self):
        counts = self.run_sync()
        self.assertEqual(counts["a_ajouter"], 2)
        self.assertEqual(self.api.writes, [])
        self.assertIn('"Films documentés"', "\n".join(self.output))

    def test_same_name_in_two_schemas_and_table_filter(self):
        counts = self.run_sync(
            nodes={"one": node(), "two": node(schema="fnl")},
            tables=[table(), table(20, schema="fnl")],
            table_filter="fnl.films",
            apply=True,
        )
        self.assertEqual(counts["ajoutee"], 2)
        self.assertEqual([c[1] for c in self.api.writes], ["table/20", "field/200"])

    def test_existing_table_and_column_preserved(self):
        existing = table(description="Documentation métier")
        existing["fields"][0]["description"] = "Visa validé"
        counts = self.run_sync(tables=[existing], apply=True)
        self.assertEqual(counts["preservee"], 2)
        self.assertEqual(self.api.writes, [])

    def test_existing_table_still_allows_empty_column_description(self):
        counts = self.run_sync(tables=[table(description="Description métier")], apply=True)
        self.assertEqual(counts["preservee"], 1)
        self.assertEqual([c[1] for c in self.api.writes], ["field/100"])

    def test_same_name_in_two_schemas_without_filter(self):
        counts = self.run_sync(
            nodes={"one": node(), "two": node(schema="fnl")},
            tables=[table(), table(20, schema="fnl")],
            apply=True,
        )
        self.assertEqual(counts["ajoutee"], 4)
        self.assertEqual(
            {c[1] for c in self.api.writes},
            {"table/10", "field/100", "table/20", "field/200"},
        )

    def test_second_apply_does_nothing(self):
        self.run_sync(apply=True)
        self.api.calls.clear()
        counts = sync.synchronize(
            {"nodes": {"one": node()}}, self.api, apply=True, emit=lambda _: None
        )
        self.assertEqual(counts["preservee"], 2)
        self.assertEqual(self.api.writes, [])

    def test_source_identifier_and_column_only_documentation(self):
        source = node(schema="raw")
        source.update(resource_type="source", identifier="physical_source", description="  ")
        counts = self.run_sync(
            nodes={},
            sources={"source.one": source},
            tables=[table(schema="raw", name="physical_source")],
            apply=True,
        )
        self.assertEqual(counts["ignoree_vide_dbt"], 1)
        self.assertEqual([c[1] for c in self.api.writes], ["field/100"])

    def test_other_database_never_matches(self):
        counts = self.run_sync(nodes={"one": node(database="other")}, apply=True)
        self.assertEqual(counts["ignoree_autre_base"], 2)
        self.assertEqual(self.api.writes, [])

    def test_missing_table_and_column(self):
        counts = self.run_sync(tables=[], apply=True)
        self.assertEqual(counts["introuvable"], 2)
        self.assertEqual(self.api.writes, [])
        target = table()
        target["fields"] = []
        counts = self.run_sync(tables=[target])
        self.assertEqual(counts["introuvable"], 1)

    def test_ambiguous_metabase_table_or_field(self):
        for targets in ([table(), table(20)], [table()]):
            if len(targets) == 1:
                targets[0]["fields"].append(dict(id=101, name="visa"))
            with self.subTest(targets=targets):
                counts = self.run_sync(tables=targets, apply=True)
                self.assertGreater(counts["ambigue"], 0)
                self.assertFalse(any(c[1].startswith("field/") for c in self.api.writes))

    def test_ambiguous_dbt_relation_is_skipped(self):
        counts = self.run_sync(nodes={"one": node(), "two": node()}, apply=True)
        self.assertEqual(counts["ambigue"], 4)
        self.assertEqual(self.api.writes, [])

    def test_empty_dbt_and_ephemeral_are_not_written(self):
        undocumented = node()
        undocumented["description"] = "\n "
        undocumented["columns"]["visa"]["description"] = ""
        counts = self.run_sync(
            nodes={"one": undocumented, "two": node(config={"materialized": "ephemeral"})},
            apply=True,
        )
        self.assertEqual(counts["ignoree_vide_dbt"], 2)
        self.assertEqual(self.api.writes, [])

    def test_filter_typo_is_reported(self):
        counts = self.run_sync(table_filter="fnl.typo")
        self.assertEqual(counts["introuvable"], 1)

    def test_connection_absent_ambiguous_or_unverifiable(self):
        for databases, database in (
            ([], {}),
            ([dict(id=3, name="cinestats-ops-db")] * 2, {}),
            ([dict(id=3, name="cinestats-ops-db")], {"engine": "postgres"}),
        ):
            api = FakeAPI([table()])
            api.databases, api.database = databases, database
            with self.assertRaises(ValueError):
                sync.synchronize({"nodes": {"one": node()}}, api, apply=True)
            self.assertEqual(api.writes, [])

    def test_recheck_preserves_description_added_after_snapshot(self):
        api = FakeAPI([table()])

        def concurrent_api(method, path, data=None):
            if method == "GET" and path.startswith(("table/", "field/")):
                return {"description": "Ajout métier concurrent"}
            return api(method, path, data)

        counts = sync.synchronize(
            {"nodes": {"one": node()}}, concurrent_api, apply=True, emit=lambda _: None
        )
        self.assertEqual(counts["preservee"], 2)
        self.assertEqual(api.writes, [])

    def test_masked_connection_details_verified_by_read_only_query(self):
        api = FakeAPI([table()])
        api.database = {"engine": "postgres"}
        query_calls = []

        def masked_api(method, path, data=None):
            if path == "dataset":
                query_calls.append((method, data))
                return {"status": "completed", "data": {"rows": [["cinema"]]}}
            return api(method, path, data)

        counts = sync.synchronize({"nodes": {"one": node()}}, masked_api, emit=lambda _: None)
        self.assertEqual(counts["a_ajouter"], 2)
        self.assertEqual(
            query_calls,
            [
                (
                    "POST",
                    {
                        "database": 3,
                        "type": "native",
                        "native": {"query": "SELECT current_database() AS database_name"},
                        "parameters": [],
                    },
                )
            ],
        )
        self.assertEqual(api.writes, [])

    def test_invalid_database_query_results_abort_before_metadata(self):
        for result in (
            {"status": "failed"},
            {"status": "completed", "data": {"rows": []}},
            {"status": "completed", "data": {"rows": [["one"], ["two"]]}},
            {"status": "completed", "data": {"rows": [[None]]}},
        ):
            api = FakeAPI([table()])
            api.database = {"engine": "postgres", "details": None}

            def masked_api(method, path, data=None, result=result, api=api):
                return result if path == "dataset" else api(method, path, data)

            with self.assertRaises(ValueError):
                sync.synchronize({"nodes": {"one": node()}}, masked_api, emit=lambda _: None)
            self.assertFalse(any("metadata" in call[1] for call in api.calls))
            self.assertEqual(api.writes, [])

    def test_credentials_never_appear_in_http_or_network_errors(self):
        for error in (
            HTTPError("https://secret-url", 403, "secret-body", {}, None),
            URLError("secret-body"),
        ):
            with patch.object(sync, "build_opener") as opener:
                opener.return_value.open.side_effect = error
                api = sync.make_api("https://example.test", "secret-key")
                with self.assertRaises(ValueError) as caught:
                    api("GET", "database")
                self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
