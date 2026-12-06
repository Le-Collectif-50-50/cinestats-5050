"""Applique le mode qualité dbt au déploiement ; observation par défaut."""

import json
import os
import re
import subprocess
import sys


REPOSITORY = "Le-Collectif-50-50/cinestats-5050"


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPOSITORY}/{path}"], text=True))


def require_success(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("SHA Git complet attendu.")
    checks = api(f"commits/{sha}/check-runs?check_name=dbt-quality&per_page=100")["check_runs"]
    checks = [check for check in checks if check["name"] == "dbt-quality"
              and check.get("app", {}).get("slug") == "github-actions"]
    if not checks:
        raise ValueError(f"Aucun contrôle dbt-quality pour {sha}.")
    latest = max(checks, key=lambda check: check["id"])
    if latest["status"] != "completed" or latest["conclusion"] != "success":
        raise ValueError(f"Dernier contrôle dbt-quality non réussi : {latest['html_url']}")
    run = re.search(r"/actions/runs/(\d+)/", latest.get("details_url", ""))
    if not run:
        raise ValueError("Origine GitHub Actions du contrôle inconnue.")
    workflow = api(f"actions/runs/{run[1]}")
    if (workflow["head_sha"] != sha
            or workflow["path"] != ".github/workflows/dbt-lineage.yml"
            or workflow["event"] not in {"push", "workflow_dispatch"}
            or workflow["head_branch"] != "main"):
        raise ValueError("Contrôle attendu : workflow dbt de main, pour le SHA déployé.")
    return latest["html_url"]


def main():
    try:
        if len(sys.argv) != 2:
            raise ValueError("Usage : python scripts/require_dbt_ci.py <SHA>")
        mode = os.environ.get("DBT_QUALITY_ENFORCEMENT", "advisory")
        if mode not in {"advisory", "blocking"}:
            raise ValueError("DBT_QUALITY_ENFORCEMENT doit valoir advisory ou blocking.")
        if not re.fullmatch(r"[0-9a-f]{40}", sys.argv[1]):
            raise ValueError("SHA Git complet attendu.")
        if mode == "advisory":
            print("Qualité dbt en observation : déploiement non conditionné au statut GitHub.")
            return 0
        print(f"Qualité dbt vérifiée : {require_success(sys.argv[1])}")
        return 0
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f"Déploiement ingestion refusé : {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
