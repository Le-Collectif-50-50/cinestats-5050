"""Intégration dbt/PostgreSQL éphémère : commentaires sans reconstruction."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PG_BIN = os.environ.get("RIC_DESCRIPTION_TEST_PG_BIN")


@unittest.skipUnless(PG_BIN, "Définir RIC_DESCRIPTION_TEST_PG_BIN pour PostgreSQL local")
class PublishDescriptionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2

        cls.temporary = tempfile.TemporaryDirectory(prefix="ric-description-ci-")
        cls.work = Path(cls.temporary.name)
        cls.pg_bin = Path(PG_BIN)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        subprocess.run(
            [
                str(cls.pg_bin / "initdb"),
                "-D",
                str(cls.work / "pg"),
                "--username=dbt_user",
                "--auth=trust",
                "--encoding=UTF8",
                "--no-locale",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                str(cls.pg_bin / "pg_ctl"),
                "-D",
                str(cls.work / "pg"),
                "-l",
                str(cls.work / "postgres.log"),
                "-o",
                f"-h 127.0.0.1 -p {cls.port} -k {cls.work}",
                "-w",
                "start",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls.connection = psycopg2.connect(
            host="127.0.0.1", port=cls.port, user="dbt_user", dbname="postgres"
        )
        cls.connection.autocommit = True
        with cls.connection.cursor() as cursor:
            cursor.execute("CREATE DATABASE ric_description_ci")
        cls.connection.close()
        cls.connection = psycopg2.connect(
            host="127.0.0.1", port=cls.port, user="dbt_user", dbname="ric_description_ci"
        )
        cls.connection.autocommit = True
        cls.project = cls.work / "project"
        (cls.project / "macros").mkdir(parents=True)
        (cls.project / "models").mkdir()
        for name in ("publish_descriptions.sql", "persist_dbt_results.sql"):
            shutil.copyfile(ROOT / "ingestion/dbt/macros" / name, cls.project / "macros" / name)
        (cls.project / "dbt_project.yml").write_text(
            "name: comment_ci\nversion: '1.0.0'\nconfig-version: 2\nprofile: comment_ci\n"
        )
        (cls.project / "profiles.yml").write_text(
            "comment_ci:\n  target: local\n  outputs:\n    local:\n"
            f"      type: postgres\n      host: 127.0.0.1\n      port: {cls.port}\n"
            "      user: dbt_user\n      password: unused\n      dbname: ric_description_ci\n"
            "      schema: doc_stage\n      threads: 1\n"
        )
        # Le modèle logique porte un alias ; le SQL ne doit jamais être exécuté.
        (cls.project / "models/logical.sql").write_text(
            "{{ config(alias='physical_films') }}\nselect 1/0 as forbidden_build"
        )
        (cls.project / "models/other.sql").write_text(
            "{{ config(schema='other', alias='physical_films') }}\nselect 1/0 as forbidden_build"
        )
        (cls.project / "models/view.sql").write_text(
            "{{ config(alias='view_films', materialized='view') }}\nselect 1/0 as forbidden_build"
        )
        (cls.project / "models/schema.yml").write_text(
            "version: 2\nmodels:\n"
            "  - name: logical\n    description: \"Film d'auteur ; ' ; DROP TABLE doc_stage.physical_films; --\"\n"
            "    columns:\n      - name: id\n        description: Visa CNC\n"
            '      - name: title\n        description: "Titre\\navec retour"\n'
            "      - name: absent\n        description: Colonne absente\n"
            "      - name: undocumented\n        description: ''\n"
            "  - name: other\n    description: Autre schéma\n"
            "  - name: view\n    description: Vue documentée\n"
            "sources:\n  - name: raw\n    schema: doc_stage\n    tables:\n"
            "      - name: logical_source\n        identifier: source_films\n"
            "        description: Source documentée\n"
            "        columns:\n          - name: id\n            description: Identifiant source\n"
        )

    @classmethod
    def tearDownClass(cls):
        cls.connection.close()
        subprocess.run(
            [
                str(cls.pg_bin / "pg_ctl"),
                "-D",
                str(cls.work / "pg"),
                "-m",
                "fast",
                "-w",
                "stop",
            ],
            check=True,
            capture_output=True,
        )
        cls.temporary.cleanup()

    def setUp(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "DROP SCHEMA IF EXISTS doc_stage CASCADE; DROP SCHEMA IF EXISTS doc_stage_other CASCADE"
            )
            cursor.execute("CREATE SCHEMA doc_stage; CREATE SCHEMA doc_stage_other")
            cursor.execute(
                "CREATE TABLE doc_stage.physical_films(id int, title text, undocumented text)"
            )
            cursor.execute("INSERT INTO doc_stage.physical_films VALUES (42, 'inchangé', NULL)")
            cursor.execute("CREATE TABLE doc_stage_other.physical_films(id int)")
            cursor.execute("CREATE TABLE doc_stage.source_films(id int)")
            cursor.execute(
                "CREATE VIEW doc_stage.view_films AS SELECT id FROM doc_stage.physical_films"
            )

    def run_macro(self, **args):
        env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false")
        command = [
            str(Path(sys.executable).parent / "dbt"),
            "run-operation",
            "publish_descriptions",
            "--project-dir",
            str(self.project),
            "--profiles-dir",
            str(self.project),
            "--no-partial-parse",
            "--args",
            json.dumps({"expected_database": "ric_description_ci", **args}),
        ]
        result = subprocess.run(command, env=env, text=True, capture_output=True)
        return result

    def comments(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT obj_description('doc_stage.physical_films'::regclass, 'pg_class'), col_description('doc_stage.physical_films'::regclass, 1)"
            )
            return cursor.fetchone()

    def test_dry_run_alias_schema_source_and_view_then_idempotence(self):
        before = self.fingerprint()
        result = self.run_macro()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"a_ajouter": 7', result.stdout)
        self.assertIn('"introuvable": 1', result.stdout)
        self.assertEqual(self.comments(), (None, None))
        result = self.run_macro(apply=True, expected_count=7)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.comments()[1], "Visa CNC")
        self.assertIn("DROP TABLE", self.comments()[0])
        self.assertEqual(before, self.fingerprint())
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT obj_description('doc_stage_other.physical_films'::regclass, 'pg_class'), obj_description('doc_stage.view_films'::regclass, 'pg_class'), col_description('doc_stage.source_films'::regclass, 1)"
            )
            self.assertEqual(
                cursor.fetchone(), ("Autre schéma", "Vue documentée", "Identifiant source")
            )
        result = self.run_macro(apply=True, expected_count=0)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"preservee": 7', result.stdout)
        self.assertNotIn('"a_ajouter"', result.stdout)

    def fingerprint(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT 'doc_stage.physical_films'::regclass::oid, c.relfilenode, c.relacl FROM pg_class c WHERE c.oid='doc_stage.physical_films'::regclass"
            )
            structure = cursor.fetchone()
            cursor.execute("SELECT * FROM doc_stage.physical_films")
            return structure, cursor.fetchall()

    def test_existing_descriptions_and_filter_preserved(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "COMMENT ON TABLE doc_stage.physical_films IS 'Métier'; COMMENT ON COLUMN doc_stage.physical_films.id IS 'Visa métier'"
            )
        result = self.run_macro(apply=True, table="doc_stage.physical_films", expected_count=1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.comments(), ("Métier", "Visa métier"))
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT obj_description('doc_stage_other.physical_films'::regclass, 'pg_class')"
            )
            self.assertIsNone(cursor.fetchone()[0])

    def test_database_and_count_guards_prevent_writes(self):
        for args, message in (
            ({"expected_database": "wrong"}, "Cible PostgreSQL différente"),
            ({"expected_count": 999}, "différent de expected_count"),
        ):
            result = self.run_macro(apply=True, **args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message, result.stdout + result.stderr)
            self.assertEqual(self.comments(), (None, None))

    def test_database_error_rolls_back_all_comments(self):
        before = self.fingerprint()
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE FUNCTION public.reject_second_comment() RETURNS event_trigger
                LANGUAGE plpgsql AS $$ BEGIN
                    IF obj_description('doc_stage.physical_films'::regclass, 'pg_class') IS NOT NULL THEN
                        RAISE EXCEPTION 'forced comment failure';
                    END IF;
                END $$;
                CREATE EVENT TRIGGER reject_second_comment ON ddl_command_start
                    WHEN TAG IN ('COMMENT') EXECUTE FUNCTION public.reject_second_comment();
            """
            )
        try:
            result = self.run_macro(apply=True, expected_count=7)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("forced comment failure", result.stdout + result.stderr)
            self.assertEqual(self.comments(), (None, None))
            self.assertEqual(before, self.fingerprint())
        finally:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "DROP EVENT TRIGGER reject_second_comment; DROP FUNCTION public.reject_second_comment()"
                )

    def test_whitespace_comment_is_empty(self):
        with self.connection.cursor() as cursor:
            cursor.execute("COMMENT ON COLUMN doc_stage.physical_films.id IS E' \\n\\t '")
        result = self.run_macro(apply=True, table="doc_stage.physical_films", expected_count=3)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.comments()[1], "Visa CNC")


if __name__ == "__main__":
    unittest.main()
