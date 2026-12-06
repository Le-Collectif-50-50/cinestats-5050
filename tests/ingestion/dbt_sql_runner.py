"""Transport partagé des régressions SQL, en lecture seule."""

import os
import subprocess


def configured():
    return bool(os.getenv("DBT_TEST_SSH") or os.getenv("DBT_TEST_POSTGRES_PORT"))


def run_readonly_sql(query):
    if not query.startswith("BEGIN READ ONLY;"):
        raise ValueError("Transaction READ ONLY obligatoire pour les régressions SQL.")
    options = ["-X", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1"]
    env = dict(os.environ)
    if os.getenv("DBT_TEST_POSTGRES_PORT"):
        # Le nouveau transport CI reste limité à la base synthétique locale.
        database = os.environ.get("DBT_TEST_DATABASE", "ric_dbt_ci")
        if database != "ric_dbt_ci":
            raise ValueError("Le transport local exige la base ric_dbt_ci.")
        command = [os.getenv("DBT_TEST_PSQL", "psql"), "-h", "127.0.0.1",
                   "-p", os.environ["DBT_TEST_POSTGRES_PORT"], "-U", "dbt_user",
                   "-d", database, *options]
        env["PGPASSWORD"] = os.environ["DBT_USER_POSTGRES_PASSWORD"]
    else:
        command = ["ssh", os.environ["DBT_TEST_SSH"], "sudo", "-n", "-u", "postgres",
                   "psql", *options, "-d", os.environ["DBT_TEST_DATABASE"]]
    return subprocess.run(command, input=query, text=True, capture_output=True,
                          check=True, env=env, timeout=60).stdout
