import argparse
import asyncio
import json
import os
import re
import socket
import shlex
import subprocess
import signal
import threading
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import psycopg
from prefect import flow, get_run_logger, task
from prefect.cache_policies import NO_CACHE
from prefect.client.orchestration import get_client
from psycopg.rows import dict_row
from pydantic import Field

from ingestion.airbyte.client import ensure_workspace_id
from ingestion.airbyte.client import extract_job_id
from ingestion.airbyte.client import extract_job_status
from ingestion.airbyte.client import find_by_name
from ingestion.airbyte.client import find_running_job_for_connection
from ingestion.airbyte.client import get_access_token
from ingestion.airbyte.client import get_api_base_url
from ingestion.airbyte.client import get_job
from ingestion.airbyte.client import is_failed_job_status
from ingestion.airbyte.client import is_running_job_status
from ingestion.airbyte.client import is_success_job_status
from ingestion.airbyte.client import list_connections
from ingestion.airbyte.client import trigger_sync


REPO_ROOT = Path("/app")
DBT_PROJECT_DIR = REPO_ROOT / "ingestion" / "dbt"
ALLOCINE_CONFIG_PATH = (
    REPO_ROOT / "ingestion" / "scraping" / "allocine" / "config.json"
)
ALLOCINE_MAIN_PATH = REPO_ROOT / "ingestion" / "scraping" / "allocine" / "main.py"
MUBI_CONFIG_PATH = (
    REPO_ROOT / "ingestion" / "scraping" / "mubi" / "config.json"
)
MUBI_MAIN_PATH = REPO_ROOT / "ingestion" / "scraping" / "mubi" / "main.py"
MUBI_CNC_CONFIG_PATH = (
    REPO_ROOT / "ingestion" / "scraping" / "mubi_cnc" / "config.json"
)
MUBI_CNC_MAIN_PATH = REPO_ROOT / "ingestion" / "scraping" / "mubi_cnc" / "main.py"
DEFAULT_AIRBYTE_SYNC_TIMEOUT_SECONDS = int(
    os.getenv("AIRBYTE_SYNC_TIMEOUT_SECONDS", "3600")
)
DEFAULT_AIRBYTE_SYNC_POLL_SECONDS = int(
    os.getenv("AIRBYTE_SYNC_POLL_SECONDS", "10")
)
REQUEST_TABLE_NAME = "ops.ingestion_run_requests"
DEFAULT_MAIN_DEPLOYMENT_NAME = "Lancer l'ingestion complete/lancer-ingestion-complete"
ALLOCINE_DEPLOYMENT_NAME = "Recuperer les donnees Allocine/lancer-scrapping-allocine"
MUBI_CNC_DEPLOYMENT_NAME = "Recuperer les donnees Mubi (CNC)/lancer-scrapping-mubi"
LEGACY_MAIN_DEPLOYMENT_NAME = "Lancer l'ingestion complete/lancer-ingestion-donnees"
FilmLimit = Annotated[int, Field(gt=0, strict=True)]
DEFAULT_REQUEST_FLOW_RUN_NAME_PREFIX = "metabase-ingestion"
CREATE_QUEUE_SQL = """
CREATE SCHEMA IF NOT EXISTS ops;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS ops.ingestion_run_requests (
  request_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  requested_at TIMESTAMP NOT NULL DEFAULT now(),
  requested_by_metabase_user TEXT NOT NULL,
  requested_by_metabase_group TEXT,
  request_reason TEXT,
  request_source TEXT NOT NULL DEFAULT 'metabase',
  request_status TEXT NOT NULL DEFAULT 'pending',
  claimed_at TIMESTAMP,
  claimed_by TEXT,
  processed_at TIMESTAMP,
  triggered_flow_run_id TEXT,
  trigger_error TEXT,
  dedupe_key TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ingestion_run_requests_status_requested_at
  ON ops.ingestion_run_requests (request_status, requested_at ASC);

DROP INDEX IF EXISTS ops.idx_ingestion_run_requests_dedupe_key_active;

CREATE UNIQUE INDEX idx_ingestion_run_requests_dedupe_key_active
  ON ops.ingestion_run_requests (dedupe_key)
  WHERE request_status IN ('pending', 'processing');

ALTER TABLE ops.ingestion_run_requests
  ALTER COLUMN request_id SET DEFAULT gen_random_uuid();

ALTER TABLE ops.ingestion_run_requests
  ADD COLUMN IF NOT EXISTS request_reason TEXT;

ALTER TABLE ops.ingestion_run_requests
  ADD COLUMN IF NOT EXISTS request_type TEXT NOT NULL DEFAULT 'ingestion'
    CHECK (request_type IN ('ingestion', 'allocine')),
  ADD COLUMN IF NOT EXISTS max_films INTEGER;

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conrelid = 'ops.ingestion_run_requests'::regclass
                   AND conname = 'allocine_request_parameters') THEN
    ALTER TABLE ops.ingestion_run_requests ADD CONSTRAINT allocine_request_parameters
      CHECK (request_type <> 'allocine' OR (
        max_films IS NOT NULL AND max_films > 0
        AND length(btrim(requested_by_metabase_user)) > 0
        AND request_reason IS NOT NULL AND length(btrim(request_reason)) > 0));
  END IF;
END $$;

ALTER TABLE ops.ingestion_run_requests
  ADD COLUMN IF NOT EXISTS visa_number TEXT,
  ADD COLUMN IF NOT EXISTS force_rescrape BOOLEAN NOT NULL DEFAULT false;

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conrelid = 'ops.ingestion_run_requests'::regclass
                   AND conname = 'allocine_target_parameters') THEN
    ALTER TABLE ops.ingestion_run_requests ADD CONSTRAINT allocine_target_parameters
      CHECK ((visa_number IS NULL AND NOT force_rescrape) OR (
        request_type = 'allocine' AND visa_number IS NOT NULL
        AND visa_number ~ '^[0-9]+$' AND visa_number ~ '[1-9]' AND max_films = 1));
  END IF;
END $$;

ALTER TABLE ops.ingestion_run_requests
  DROP COLUMN IF EXISTS requested_extraction_date;

-- Mubi partage la file et le verrou global avec ingestion et Allociné.
ALTER TABLE ops.ingestion_run_requests DROP CONSTRAINT IF EXISTS ingestion_run_requests_request_type_check;
ALTER TABLE ops.ingestion_run_requests ADD CONSTRAINT ingestion_run_requests_request_type_check
  CHECK (request_type IN ('ingestion', 'allocine', 'mubi'));
ALTER TABLE ops.ingestion_run_requests DROP CONSTRAINT IF EXISTS allocine_target_parameters;
ALTER TABLE ops.ingestion_run_requests ADD CONSTRAINT allocine_target_parameters
  CHECK ((visa_number IS NULL AND NOT force_rescrape) OR (
    request_type IN ('allocine', 'mubi') AND visa_number IS NOT NULL
    AND visa_number ~ '^[0-9]+$' AND visa_number ~ '[1-9]' AND max_films = 1));
ALTER TABLE ops.ingestion_run_requests DROP CONSTRAINT IF EXISTS mubi_request_parameters;
ALTER TABLE ops.ingestion_run_requests ADD CONSTRAINT mubi_request_parameters
  CHECK (request_type <> 'mubi' OR (
    max_films IS NOT NULL AND max_films > 0
    AND length(btrim(requested_by_metabase_user)) > 0
    AND request_reason IS NOT NULL AND length(btrim(request_reason)) > 0));
-- Échoue sans modifier les données si plusieurs demandes sont déjà actives.
CREATE UNIQUE INDEX IF NOT EXISTS idx_ingestion_run_requests_global_active
  ON ops.ingestion_run_requests ((true)) WHERE request_status IN ('pending', 'processing');

"""


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _main_deployment_name() -> str:
    configured = os.getenv("INGESTION_REQUEST_MAIN_DEPLOYMENT_NAME", DEFAULT_MAIN_DEPLOYMENT_NAME)
    # Les .env existants sont conservés au déploiement : migrer l'ancien nom connu.
    return DEFAULT_MAIN_DEPLOYMENT_NAME if configured == LEGACY_MAIN_DEPLOYMENT_NAME else configured


def _validate_film_limit(max_films: int) -> None:
    if isinstance(max_films, bool) or not isinstance(max_films, int) or max_films < 1:
        raise ValueError("max_films doit être un entier strictement positif")


def _validate_allocine_target(visa_number: str | None, force_rescrape: bool) -> None:
    if not isinstance(force_rescrape, bool):
        raise ValueError("force_rescrape doit être un booléen")
    if visa_number is None:
        if force_rescrape:
            raise ValueError("Le forçage exige un visa CNC explicite")
    elif not isinstance(visa_number, str) or not re.fullmatch(r"[0-9]+", visa_number) or not any(
        digit != "0" for digit in visa_number
    ):
        raise ValueError("Le visa CNC doit être une chaîne de chiffres strictement positive")


@dataclass(frozen=True)
class IngestionRequestSettings:
    database_host: str
    database_port: int
    database_name: str
    database_user: str
    database_password: str
    claim_timeout_seconds: int
    claimed_by: str
    main_deployment_name: str
    flow_run_name_prefix: str
    auto_init_queue_schema: bool
    run_airbyte_sync_step: bool
    run_dbt_phase_2_step: bool
    airbyte_connection_names: list[str]

    @classmethod
    def from_env(cls) -> "IngestionRequestSettings":
        settings = cls(
            database_host=os.getenv("POSTGRES_HOST", ""),
            database_port=int(os.getenv("POSTGRES_PORT", "5432")),
            database_name=os.getenv("POSTGRES_DB", ""),
            database_user=os.getenv("INGESTION_REQUEST_POSTGRES_USER", "prefect_user"),
            database_password=os.getenv(
                "INGESTION_REQUEST_POSTGRES_PASSWORD",
                "",
            ),
            claim_timeout_seconds=int(
                os.getenv("INGESTION_REQUEST_CLAIM_TIMEOUT_SECONDS", "3600")
            ),
            claimed_by=os.getenv(
                "INGESTION_REQUEST_CLAIMED_BY",
                socket.gethostname() or "prefect-worker",
            ),
            main_deployment_name=_main_deployment_name(),
            flow_run_name_prefix=os.getenv(
                "INGESTION_REQUEST_FLOW_RUN_NAME_PREFIX",
                DEFAULT_REQUEST_FLOW_RUN_NAME_PREFIX,
            ),
            auto_init_queue_schema=_parse_bool(
                os.getenv("INGESTION_REQUEST_AUTO_INIT_QUEUE_SCHEMA"),
                default=False,
            ),
            run_airbyte_sync_step=_parse_bool(
                os.getenv("INGESTION_REQUEST_RUN_AIRBYTE_SYNC_STEP"),
                default=True,
            ),
            run_dbt_phase_2_step=_parse_bool(
                os.getenv("INGESTION_REQUEST_RUN_DBT_PHASE_2_STEP"),
                default=True,
            ),
            airbyte_connection_names=_parse_csv(
                os.getenv("INGESTION_REQUEST_AIRBYTE_CONNECTION_NAMES")
            ),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        required = {
            "POSTGRES_HOST": self.database_host,
            "POSTGRES_DB": self.database_name,
            "INGESTION_REQUEST_POSTGRES_USER": self.database_user,
            "INGESTION_REQUEST_POSTGRES_PASSWORD": self.database_password,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError(
                f"Missing required ingestion request environment variables: {', '.join(missing)}"
            )
        if self.run_airbyte_sync_step and not self.airbyte_connection_names:
            raise ValueError(
                "INGESTION_REQUEST_RUN_AIRBYTE_SYNC_STEP=true requires INGESTION_REQUEST_AIRBYTE_CONNECTION_NAMES."
            )


def _connect_request_db(
    settings: IngestionRequestSettings,
) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=settings.database_host,
        port=settings.database_port,
        dbname=settings.database_name,
        user=settings.database_user,
        password=settings.database_password,
        row_factory=dict_row,
    )


def _ensure_request_queue(settings: IngestionRequestSettings) -> None:
    if not settings.auto_init_queue_schema:
        return
    with _connect_request_db(settings) as connection:
        with connection.cursor() as cursor:
            cursor.execute(CREATE_QUEUE_SQL)
        connection.commit()


def _claim_next_request(
    settings: IngestionRequestSettings,
) -> dict[str, Any] | None:
    claim_sql = f"""
    WITH candidate AS (
        SELECT request_id
        FROM {REQUEST_TABLE_NAME}
        WHERE request_status = 'pending'
        ORDER BY requested_at ASC
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE {REQUEST_TABLE_NAME} AS requests
    SET
        request_status = 'processing',
        claimed_at = now(),
        claimed_by = %(claimed_by)s
    FROM candidate
    WHERE requests.request_id = candidate.request_id
    RETURNING requests.*;
    """

    with _connect_request_db(settings) as connection:
        with connection.cursor() as cursor:
            cursor.execute(claim_sql, {"claimed_by": settings.claimed_by})
            row = cursor.fetchone()
        connection.commit()
        return row


def _mark_request_processing(
    settings: IngestionRequestSettings,
    *,
    request_id: UUID,
    flow_run_id: str | None = None,
) -> None:
    sql = f"""
    UPDATE {REQUEST_TABLE_NAME}
    SET
        request_status = CASE WHEN request_status IN ('success', 'failed')
                              THEN request_status ELSE 'processing' END,
        claimed_at = COALESCE(claimed_at, now()),
        triggered_flow_run_id = COALESCE(%(flow_run_id)s, triggered_flow_run_id),
        trigger_error = CASE WHEN request_status = 'failed' THEN trigger_error ELSE NULL END
    WHERE request_id = %(request_id)s;
    """

    with _connect_request_db(settings) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                sql,
                {
                    "request_id": str(request_id),
                    "flow_run_id": flow_run_id,
                },
            )
        connection.commit()


def _mark_request_failed(
    settings: IngestionRequestSettings,
    *,
    request_id: UUID,
    error_message: str,
) -> None:
    sql = f"""
    UPDATE {REQUEST_TABLE_NAME}
    SET
        request_status = 'failed',
        processed_at = now(),
        trigger_error = %(error_message)s
    WHERE request_id = %(request_id)s;
    """

    with _connect_request_db(settings) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                sql,
                {
                    "request_id": str(request_id),
                    "error_message": error_message[:4000],
                },
            )
        connection.commit()


def _mark_request_success(
    settings: IngestionRequestSettings,
    *,
    request_id: UUID,
) -> None:
    sql = f"""
    UPDATE {REQUEST_TABLE_NAME}
    SET
        request_status = 'success',
        processed_at = now(),
        trigger_error = NULL
    WHERE request_id = %(request_id)s;
    """

    with _connect_request_db(settings) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, {"request_id": str(request_id)})
        connection.commit()


def _requeue_stale_claims(settings: IngestionRequestSettings) -> list[str]:
    sql = f"""
    UPDATE {REQUEST_TABLE_NAME}
    SET
        request_status = 'pending',
        claimed_at = NULL,
        claimed_by = NULL,
        trigger_error = CASE
            WHEN trigger_error IS NULL OR trigger_error = '' THEN
                'Stale processing request requeued by maintenance flow.'
            ELSE
                trigger_error || E'\\nStale processing request requeued by maintenance flow.'
        END
    WHERE request_status = 'processing'
      AND triggered_flow_run_id IS NULL
      AND claimed_at < now() - (%(claim_timeout_seconds)s * interval '1 second')
    RETURNING request_id::text;
    """

    with _connect_request_db(settings) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                sql,
                {"claim_timeout_seconds": settings.claim_timeout_seconds},
            )
            rows = cursor.fetchall()
        connection.commit()
        return [row["request_id"] for row in rows]


def _build_request_parameters(
    settings: IngestionRequestSettings,
    *,
    request_id: UUID,
) -> dict[str, object]:
    return {
        "request_id": str(request_id),
        "run_airbyte_sync_step": settings.run_airbyte_sync_step,
        "run_dbt_phase_2_step": settings.run_dbt_phase_2_step,
        "airbyte_connection_names": (
            settings.airbyte_connection_names
            if settings.run_airbyte_sync_step
            else None
        ),
    }


async def _trigger_ingestion_request_run(
    settings: IngestionRequestSettings,
    *,
    request_row: dict[str, Any],
) -> str:
    request_id = request_row["request_id"]
    request_type = request_row.get("request_type", "ingestion")
    if request_type in {"allocine", "mubi"}:
        max_films = request_row.get("max_films")
        _validate_film_limit(max_films)
        deployment_name = ALLOCINE_DEPLOYMENT_NAME if request_type == "allocine" else MUBI_CNC_DEPLOYMENT_NAME
        parameters = {"request_id": str(request_id), "max_films": max_films}
        visa_number = request_row.get("visa_number")
        force_rescrape = request_row.get("force_rescrape", False)
        _validate_allocine_target(visa_number, force_rescrape)
        if visa_number is not None:
            if max_films != 1:
                raise ValueError("Une demande par visa doit avoir max_films=1")
            parameters.update(visa_number=visa_number, force_rescrape=force_rescrape,
                              airbyte_connection_names=settings.airbyte_connection_names)
        if request_type == "mubi":
            parameters["airbyte_connection_names"] = settings.airbyte_connection_names
    elif request_type == "ingestion":
        deployment_name = settings.main_deployment_name
        parameters = _build_request_parameters(settings, request_id=request_id)
    else:
        raise ValueError(f"Type de demande inconnu : {request_type}")
    labels = {
        "request_id": str(request_id),
        "request_source": str(request_row["request_source"]),
        "requested_by": str(request_row["requested_by_metabase_user"]),
        "request_type": request_type,
    }

    async with get_client() as client:
        deployment = await client.read_deployment_by_name(
            deployment_name
        )
        flow_run = await client.create_flow_run_from_deployment(
            deployment.id,
            parameters=parameters,
            name=f"metabase-{request_type}-{request_id}" if request_type in {"allocine", "mubi"}
                 else f"{settings.flow_run_name_prefix}-{request_id}",
            idempotency_key=str(request_id),
            labels=labels,
        )
    return str(flow_run.id)


async def _reconcile_allocine_requests(settings: IngestionRequestSettings) -> None:
    """Récupérer aussi les annulations/crashes survenus hors du corps du flow."""
    with _connect_request_db(settings) as connection:
        rows = connection.execute(f"""
            SELECT request_id, triggered_flow_run_id FROM {REQUEST_TABLE_NAME}
            WHERE request_type IN ('allocine', 'mubi') AND request_status = 'processing'
              AND triggered_flow_run_id IS NOT NULL
        """).fetchall()
    if not rows:
        return
    async with get_client() as client:
        for row in rows:
            try:
                run = await client.read_flow_run(UUID(row["triggered_flow_run_id"]))
            except Exception:
                get_run_logger().exception("État Prefect inaccessible pour %s", row["request_id"])
                continue
            if run.state and run.state.is_final():
                if run.state.is_completed():
                    _mark_request_success(settings, request_id=row["request_id"])
                else:
                    _mark_request_failed(settings, request_id=row["request_id"],
                                         error_message=f"Prefect {run.state.name}: {run.state.message or ''}")


def _run(command: list[str], step_name: str, cwd: Path | None = None,
         timeout_seconds: float | None = None) -> None:
    logger = get_run_logger()
    pretty_command = " ".join(shlex.quote(part) for part in command)
    logger.info("Starting step '%s' with command: %s", step_name, pretty_command)

    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=timeout_seconds is not None,
    )
    expired = threading.Event()

    def stop_process_group():
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            except ProcessLookupError:
                # Le groupe peut disparaître entre poll() et killpg() : il est déjà arrêté.
                pass

    def expire():
        expired.set()
        stop_process_group()

    timer = threading.Timer(timeout_seconds, expire) if timeout_seconds is not None else None
    if timer:
        timer.daemon = True
        timer.start()
    try:
        if process.stdout is not None:
            for line in process.stdout:
                logger.info("[%s] %s", step_name, line.rstrip())
        return_code = process.wait()
    except BaseException:
        if timeout_seconds is not None:
            stop_process_group()
        raise
    finally:
        if timer:
            timer.cancel()
    if expired.is_set():
        raise subprocess.TimeoutExpired(command, timeout_seconds)
    if return_code != 0:
        raise subprocess.CalledProcessError(return_code, command)

    logger.info("Finished step '%s' successfully.", step_name)


def _wait_for_airbyte_job(
    *,
    api_base_url: str,
    token: str,
    job_id: str,
    connection_name: str,
    timeout_seconds: int,
    poll_seconds: int,
) -> None:
    logger = get_run_logger()
    started_at = time.monotonic()

    while True:
        job = get_job(api_base_url, token, job_id)
        status = extract_job_status(job)
        elapsed_seconds = int(time.monotonic() - started_at)
        logger.info(
            "Airbyte job status: connection=%s job_id=%s status=%s elapsed_seconds=%s",
            connection_name,
            job_id,
            status or "unknown",
            elapsed_seconds,
        )

        if is_success_job_status(status):
            logger.info(
                "Airbyte sync completed successfully: connection=%s job_id=%s",
                connection_name,
                job_id,
            )
            return

        if is_failed_job_status(status):
            raise RuntimeError(
                f"Airbyte sync failed for connection '{connection_name}' with job {job_id} and status '{status}'."
            )

        if not is_running_job_status(status):
            raise RuntimeError(
                f"Airbyte sync returned unexpected status '{status}' for connection '{connection_name}' and job {job_id}."
            )

        if (time.monotonic() - started_at) >= timeout_seconds:
            raise TimeoutError(
                f"Airbyte sync timed out after {timeout_seconds}s for connection '{connection_name}' and job {job_id}."
            )

        time.sleep(poll_seconds)


def _run_airbyte_sync_step(
    enabled: bool = True,
    connection_names: list[str] | None = None,
) -> None:
    logger = get_run_logger()
    requested_names = (
        _parse_csv(os.getenv("INGESTION_REQUEST_AIRBYTE_CONNECTION_NAMES"))
        if connection_names is None
        else connection_names
    )
    logger.info(
        "Task parameters: enabled=%s, connection_names=%s",
        enabled,
        requested_names,
    )
    if not enabled:
        logger.info("Airbyte sync phase skipped.")
        return

    if not requested_names:
        raise ValueError(
            "Airbyte sync phase was enabled but no connection names were provided."
        )

    api_base_url = get_api_base_url()
    token = get_access_token(api_base_url)
    workspace_id = ensure_workspace_id(api_base_url, token)
    connections = list_connections(api_base_url, token, workspace_id)

    for connection_name in requested_names:
        connection = find_by_name(connections, connection_name)
        if connection is None:
            available_names = sorted(
                str(item.get("name"))
                for item in connections
                if item.get("name")
            )
            raise RuntimeError(
                f"Unable to find Airbyte connection named '{connection_name}'. Available connections: {available_names}"
            )

        connection_id = str(connection["connectionId"])
        running_job = find_running_job_for_connection(
            api_base_url,
            token,
            connection_id=connection_id,
        )
        if running_job is not None:
            job_id = extract_job_id(running_job)
            logger.info(
                "Reusing running Airbyte sync job: connection=%s connection_id=%s job_id=%s",
                connection_name,
                connection_id,
                job_id,
            )
        else:
            created_job = trigger_sync(api_base_url, token, connection_id)
            job_id = extract_job_id(created_job)
            logger.info(
                "Triggered Airbyte sync job: connection=%s connection_id=%s job_id=%s",
                connection_name,
                connection_id,
                job_id,
            )

        _wait_for_airbyte_job(
            api_base_url=api_base_url,
            token=token,
            job_id=job_id,
            connection_name=connection_name,
            timeout_seconds=DEFAULT_AIRBYTE_SYNC_TIMEOUT_SECONDS,
            poll_seconds=DEFAULT_AIRBYTE_SYNC_POLL_SECONDS,
        )


@flow(
    name="Synchroniser les sources",
    description="Declenche les synchronisations Airbyte lorsqu'elles sont activees pour ce run.",
)
def run_airbyte_sync(
    enabled: bool = True,
    connection_names: list[str] | None = None,
) -> None:
    _run_airbyte_sync_step(
        enabled=enabled,
        connection_names=connection_names,
    )


def _run_dbt_phase_1_step() -> None:
    _run(
        [
            "dbt",
            "build",
            "--select",
            "tag:phase1",
            "--profile",
            "ric",
            "--project-dir",
            str(DBT_PROJECT_DIR),
        ],
        step_name="Preparer les donnees",
        cwd=REPO_ROOT,
    )


@flow(
    name="Preparer les donnees",
    description="Execute la preparation dbt des donnees CNC.",
)
def run_dbt_phase_1() -> None:
    _run_dbt_phase_1_step()


def _run_allocine_scraping_step(
    config_path: str = str(ALLOCINE_CONFIG_PATH), max_films: int = 10,
    visa_number: str | None = None, force_rescrape: bool = False,
) -> None:
    _validate_film_limit(max_films)
    logger = get_run_logger()
    _validate_allocine_target(visa_number, force_rescrape)
    target_args = ["--source-id", visa_number, "--require-success"] if visa_number is not None else []
    if force_rescrape:
        target_args.append("--force")
    logger.info("Task parameters: config_path=%s, max_films=%s", config_path, max_films)
    _run(
        [
            "python3",
            "-u",
            str(ALLOCINE_MAIN_PATH),
            "sync",
            "--config",
            config_path,
            "--limit",
            str(max_films),
        ] + target_args,
        step_name="Recuperer les donnees Allocine",
        cwd=REPO_ROOT,
    )


@flow(
    name="Recuperer les donnees Allocine",
    description="Airbyte puis scraping Allociné ; avec visa_number, publication dbt incluse.",
)
def run_allocine_scraping(
    config_path: str = str(ALLOCINE_CONFIG_PATH), max_films: FilmLimit = 10,
    request_id: str | None = None,
    visa_number: str | None = None, force_rescrape: bool = False,
    airbyte_connection_names: list[str] | None = None,
) -> None:
    request_uuid = UUID(request_id) if request_id is not None else None
    settings = IngestionRequestSettings.from_env() if request_uuid is not None else None
    if settings is not None:
        _mark_request_processing(settings, request_id=request_uuid)
    try:
        _validate_allocine_target(visa_number, force_rescrape)
        _validate_film_limit(max_films)
        _run_airbyte_sync_step(enabled=True, connection_names=airbyte_connection_names)
        if visa_number is None:
            _run_allocine_scraping_step(config_path=config_path, max_films=max_films)
        else:
            _run_allocine_scraping_step(config_path=config_path, max_films=1,
                                       visa_number=visa_number, force_rescrape=force_rescrape)
            _run_dbt_phase_2_step()
    except Exception as exc:
        if settings is not None:
            _mark_request_failed(settings, request_id=request_uuid, error_message=str(exc))
        raise
    if settings is not None:
        _mark_request_success(settings, request_id=request_uuid)


def _run_mubi_scraping_step(config_path: str = str(MUBI_CONFIG_PATH)) -> None:
    logger = get_run_logger()
    logger.info("Task parameters: config_path=%s", config_path)
    _run(
        [
            "python3",
            "-u",
            str(MUBI_MAIN_PATH),
            "sync",
            "--config",
            config_path,
        ],
        step_name="Recuperer les donnees Mubi",
        cwd=REPO_ROOT,
    )


@flow(
    name="Recuperer les donnees Mubi",
    description="Lance le scraping Mubi (festivals et palmares) avec la configuration fournie.",
)
def run_mubi_scraping(config_path: str = str(MUBI_CONFIG_PATH)) -> None:
    _run_mubi_scraping_step(config_path=config_path)


async def _wait_for_matching_predecessor(flow_run_id: str) -> None:
    deadline = time.monotonic() + 6 * 3600
    logger = get_run_logger()
    async with get_client() as client:
        while True:
            run = await client.read_flow_run(UUID(flow_run_id))
            if run.state is not None and run.state.is_final():
                logger.info("Run préalable terminé : %s (%s)", flow_run_id, run.state.name)
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Run préalable encore actif après six heures")
            logger.info("Attente du run préalable %s ; aucun navigateur de matching ouvert", flow_run_id)
            await asyncio.sleep(30)


@flow(
    name="Rechercher les identifiants MUBI et TMDB",
    description="Recherche manuelle des IDs manquants ; propositions et preuves dans ops.",
)
def run_missing_id_matching(
    provider: Literal["all", "mubi", "tmdb"] = "all",
    max_films: FilmLimit = 10,
    visa_number: str | None = None,
    max_candidates: FilmLimit = 10,
    dry_run: bool = False,
    visa_numbers: list[str] | None = None,
    skip_processed: bool = False,
    wait_for_flow_run_id: str | None = None,
) -> None:
    _validate_film_limit(max_films)
    if provider not in {"all", "mubi", "tmdb"}:
        raise ValueError("provider doit valoir all, mubi ou tmdb")
    if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 1:
        raise ValueError("max_candidates doit être un entier strictement positif")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run doit être un booléen")
    if not isinstance(skip_processed, bool):
        raise ValueError("skip_processed doit être un booléen")
    if visa_numbers is not None:
        if visa_number is not None or not isinstance(visa_numbers, list) or not visa_numbers:
            raise ValueError("Fournir visa_number ou une liste non vide visa_numbers")
        for visa in visa_numbers:
            _validate_allocine_target(visa, False)
        if len(set(visa_numbers)) != len(visa_numbers) or len(visa_numbers) > max_films:
            raise ValueError("visa_numbers doit être sans doublons et respecter max_films")
    _validate_allocine_target(visa_number, False)
    if wait_for_flow_run_id is not None:
        UUID(wait_for_flow_run_id)
        asyncio.run(_wait_for_matching_predecessor(wait_for_flow_run_id))
    command = [
        "python3", "-u", "-m", "ingestion.scraping.id_matching",
        "--provider", provider, "--limit", str(max_films),
        "--max-candidates", str(max_candidates),
    ]
    if visa_number is not None:
        command.extend(["--visa", visa_number])
    if dry_run:
        command.append("--dry-run")
    if visa_numbers is not None:
        command.extend(["--visas", *visa_numbers])
    if skip_processed:
        command.append("--skip-processed")
    _run(command, step_name="Rechercher les identifiants MUBI et TMDB", cwd=REPO_ROOT)


def _mubi_pending(config_path: str, visa_number: str | None = None) -> dict:
    from ingestion.scraping.mubi_cnc.main import _load_json
    from ingestion.scraping.mubi_cnc.bounded import pending_work

    config = _load_json(config_path)
    config.update(visa_number=visa_number, force_rescrape=False)
    return pending_work(config)


def _run_mubi_phase(config_path, phase, *, max_films=10, page_limit=25,
                    visa_number=None, force_rescrape=False, job_timeout_seconds=900):
    _validate_film_limit(max_films)
    _validate_allocine_target(visa_number, force_rescrape)
    if isinstance(page_limit, bool) or not isinstance(page_limit, int) or page_limit < 1:
        raise ValueError("page_limit doit être un entier strictement positif")
    if isinstance(job_timeout_seconds, bool) or not isinstance(job_timeout_seconds, int) or not 1 <= job_timeout_seconds <= 900:
        raise ValueError("Budget de collecte entre 1 et 900 secondes requis")
    command = ["python3", "-u", str(MUBI_CNC_MAIN_PATH), "sync", "--config", config_path,
               "--phase", phase, "--page-limit", str(page_limit),
               "--job-timeout-seconds", str(job_timeout_seconds), "--limit", str(max_films)]
    if visa_number is not None:
        command.extend(["--visa", visa_number])
    if force_rescrape:
        command.append("--force")
    _run(command, step_name=f"Mubi CNC {phase}", cwd=REPO_ROOT,
         timeout_seconds=job_timeout_seconds + 60)


@flow(name="Collecter les palmares Mubi par lot", flow_run_name="mubi-palmares-lot-{batch_number}")
def run_mubi_awards_batch(config_path: str, max_films: FilmLimit = 10,
                          visa_number: str | None = None, force_rescrape: bool = False,
                          job_timeout_seconds: int = 900, batch_number: int = 1):
    _run_mubi_phase(config_path, "awards", max_films=max_films, visa_number=visa_number,
                    force_rescrape=force_rescrape, job_timeout_seconds=job_timeout_seconds)


@flow(name="Collecter les editions Mubi par lot", flow_run_name="mubi-festivals-lot-{batch_number}")
def run_mubi_festival_batch(config_path: str, page_limit: FilmLimit = 25,
                            visa_number: str | None = None, job_timeout_seconds: int = 900,
                            batch_number: int = 1):
    _run_mubi_phase(config_path, "festivals", page_limit=page_limit, visa_number=visa_number,
                    job_timeout_seconds=job_timeout_seconds)


def _run_mubi_cnc_scraping_step(
    config_path: str = str(MUBI_CNC_CONFIG_PATH), max_films: int = 10,
    visa_number: str | None = None, force_rescrape: bool = False,
    batch_size: int = 10, festival_page_limit: int = 25, job_timeout_seconds: int = 900,
) -> None:
    _validate_film_limit(max_films)
    _validate_film_limit(batch_size)
    _validate_film_limit(festival_page_limit)
    if isinstance(job_timeout_seconds, bool) or not isinstance(job_timeout_seconds, int) or not 1 <= job_timeout_seconds <= 900:
        raise ValueError("Budget de collecte entre 1 et 900 secondes requis")
    _validate_allocine_target(visa_number, force_rescrape)
    logger = get_run_logger()
    done, batch = 0, 0
    while done < (1 if visa_number else max_films):
        before = _mubi_pending(config_path, visa_number)
        if not before["film_ids"] and not (force_rescrape and batch == 0):
            break
        count = min(batch_size, max_films - done, max(1, len(before["film_ids"])))
        batch += 1
        run_mubi_awards_batch(config_path=config_path, max_films=count,
                             visa_number=visa_number, force_rescrape=force_rescrape,
                             job_timeout_seconds=job_timeout_seconds, batch_number=batch)
        after = _mubi_pending(config_path, visa_number)
        progress = len(set(before["film_ids"]) - set(after["film_ids"]))
        if force_rescrape and batch == 1:
            progress = max(progress, 1)
        if not progress:
            raise RuntimeError("Lot palmarès sans progression ; checkpoints conservés")
        done += progress
        logger.info("Palmarès : %s films terminés dans ce parcours ; %s encore éligibles", done, len(after["film_ids"]))
    batch = 0
    while True:
        before = _mubi_pending(config_path, visa_number)
        if not before["festival_pages"]:
            break
        batch += 1
        run_mubi_festival_batch(config_path=config_path, page_limit=festival_page_limit,
                               visa_number=visa_number, job_timeout_seconds=job_timeout_seconds,
                               batch_number=batch)
        after = _mubi_pending(config_path, visa_number)
        logger.info("Éditions : %s pages candidates restantes", after["festival_pages"])
        if after["festival_pages"] >= before["festival_pages"]:
            raise RuntimeError("Lot éditions sans progression ; checkpoints conservés")


@flow(
    name="Recuperer les donnees Mubi (CNC)",
    description="Airbyte, lots bornés de palmarès puis d'éditions Mubi, et publication dbt.",
)
def run_mubi_cnc_scraping(
    config_path: str = str(MUBI_CNC_CONFIG_PATH), max_films: FilmLimit = 10,
    request_id: str | None = None,
    visa_number: str | None = None, force_rescrape: bool = False,
    airbyte_connection_names: list[str] | None = None,
    batch_size: FilmLimit = 10, festival_page_limit: FilmLimit = 25,
    job_timeout_seconds: Annotated[int, Field(gt=0, le=900, strict=True)] = 900,
) -> None:
    request_uuid = UUID(request_id) if request_id is not None else None
    settings = IngestionRequestSettings.from_env() if request_uuid is not None else None
    if settings is not None:
        _mark_request_processing(settings, request_id=request_uuid)
    try:
        _validate_allocine_target(visa_number, force_rescrape)
        _validate_film_limit(max_films)
        _validate_film_limit(batch_size)
        _validate_film_limit(festival_page_limit)
        if isinstance(job_timeout_seconds, bool) or not isinstance(job_timeout_seconds, int) or not 1 <= job_timeout_seconds <= 900:
            raise ValueError("Budget de collecte entre 1 et 900 secondes requis")
        _run_airbyte_sync_step(enabled=True, connection_names=airbyte_connection_names)
        _run_mubi_cnc_scraping_step(config_path=config_path, max_films=max_films,
                                    visa_number=visa_number, force_rescrape=force_rescrape,
                                    batch_size=batch_size, festival_page_limit=festival_page_limit,
                                    job_timeout_seconds=job_timeout_seconds)
        _run_dbt_phase_2_step()
    except Exception as exc:
        if settings is not None:
            _mark_request_failed(settings, request_id=request_uuid, error_message=str(exc))
        raise
    if settings is not None:
        _mark_request_success(settings, request_id=request_uuid)


@task(name="Publier les descriptions dbt", retries=2, retry_delay_seconds=10,
      persist_result=False, cache_policy=NO_CACHE)
def publish_dbt_descriptions() -> None:
    """Publier uniquement les commentaires ; reprise indépendante du build dbt."""
    database = os.environ.get("POSTGRES_DB", "").strip()
    if not database:
        raise ValueError("POSTGRES_DB requis pour publier les descriptions dbt")
    # Ne pas remplacer les artefacts du build que le monitoring vient de lire.
    with tempfile.TemporaryDirectory(prefix="ric-dbt-descriptions-") as temporary:
        directory = Path(temporary)
        _run(
            [
                "dbt", "run-operation", "publish_descriptions",
                "--profile", "ric", "--project-dir", str(DBT_PROJECT_DIR),
                "--profiles-dir", str(DBT_PROJECT_DIR / "profiles"),
                "--target-path", str(directory / "target"),
                "--log-path", str(directory / "logs"),
                "--args", json.dumps({"expected_database": database, "apply": True}),
            ],
            step_name="Publier les descriptions dbt",
            cwd=REPO_ROOT,
            timeout_seconds=300,
        )


def _run_dbt_phase_2_step() -> None:
    _run(
        [
            "dbt",
            "build",
            "--select",
            "+tag:phase2",
            "--profile",
            "ric",
            "--project-dir",
            str(DBT_PROJECT_DIR),
        ],
        step_name="Finaliser les donnees",
        cwd=REPO_ROOT,
    )
    try:
        publish_dbt_descriptions()
    except Exception:
        # Le build a réussi : une panne de documentation ne doit pas provoquer
        # sa reconstruction lors d'une reprise de la demande d'ingestion.
        get_run_logger().exception(
            "Données finalisées ; publication des descriptions échouée après reprises. "
            "Relancer uniquement dbt run-operation publish_descriptions."
        )


@flow(
    name="Finaliser les donnees",
    description="Execute la phase dbt finale lorsque cette etape est activee.",
)
def run_dbt_phase_2() -> None:
    _run_dbt_phase_2_step()


@flow(
    name="Lancer l'ingestion complete",
    description="Orchestre Airbyte puis les deux phases dbt, sans aucun scraping.",
)
def main_ingestion_flow(
    request_id: str | None = None,
    run_airbyte_sync_step: bool = True,
    run_dbt_phase_2_step: bool = True,
    airbyte_connection_names: list[str] | None = None,
) -> None:
    logger = get_run_logger()
    logger.info(
        "Flow parameters: run_airbyte_sync_step=%s, run_dbt_phase_2_step=%s, airbyte_connection_names=%s",
        run_airbyte_sync_step,
        run_dbt_phase_2_step,
        airbyte_connection_names or [],
    )
    request_settings = None
    request_uuid = None
    if request_id is not None:
        request_uuid = UUID(request_id)
        request_settings = IngestionRequestSettings.from_env()
        _mark_request_processing(
            request_settings,
            request_id=request_uuid,
        )

    try:
        _run_airbyte_sync_step(
            enabled=run_airbyte_sync_step,
            connection_names=airbyte_connection_names,
        )
        _run_dbt_phase_1_step()
        if run_dbt_phase_2_step:
            _run_dbt_phase_2_step()
    except Exception as exc:
        if request_settings is not None and request_uuid is not None:
            _mark_request_failed(
                request_settings,
                request_id=request_uuid,
                error_message=str(exc),
            )
        raise

    if request_settings is not None and request_uuid is not None:
        _mark_request_success(
            request_settings,
            request_id=request_uuid,
        )


@flow(
    name="Traiter les demandes d'ingestion",
    description="Claim une requete Metabase et declenche l'ingestion ou le scraping Allocine selon request_type.",
)
def dispatch_ingestion_requests(max_requests_per_run: int = 1) -> int:
    logger = get_run_logger()
    settings = IngestionRequestSettings.from_env()
    _ensure_request_queue(settings)

    asyncio.run(_reconcile_allocine_requests(settings))

    processed_count = 0
    for _ in range(max_requests_per_run):
        request_row = _claim_next_request(settings)
        if request_row is None:
            logger.info("No pending ingestion request found.")
            break

        request_id = request_row["request_id"]
        logger.info(
            "Claimed request %s from %s.",
            request_id,
            request_row["requested_by_metabase_user"],
        )

        try:
            flow_run_id = asyncio.run(
                _trigger_ingestion_request_run(
                    settings,
                    request_row=request_row,
                )
            )
        except Exception as exc:
            logger.exception("Prefect trigger failed for request %s.", request_id)
            _mark_request_failed(
                settings,
                request_id=request_id,
                error_message=str(exc),
            )
        else:
            _mark_request_processing(
                settings,
                request_id=request_id,
                flow_run_id=flow_run_id,
            )
            logger.info(
                "Triggered flow run %s for request %s.",
                flow_run_id,
                request_id,
            )

        processed_count += 1

    logger.info("Dispatcher processed_count=%s", processed_count)
    return processed_count


@flow(
    name="Requeue les demandes d'ingestion stale",
    description="Maintenance explicite: remet en pending les requetes processing trop anciennes sans flow run associe.",
)
def requeue_stale_ingestion_requests() -> int:
    logger = get_run_logger()
    settings = IngestionRequestSettings.from_env()
    _ensure_request_queue(settings)
    request_ids = _requeue_stale_claims(settings)
    if request_ids:
        logger.info("Requeued stale requests: %s", ", ".join(request_ids))
    else:
        logger.info("No stale processing requests to requeue.")
    return len(request_ids)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Flows Prefect du module ingestion"
    )
    parser.add_argument(
        "flow_name",
        nargs="?",
        default="main-ingestion",
        choices=[
            "main-ingestion",
            "dispatch-ingestion-requests",
            "requeue-stale-ingestion-requests",
        ],
    )
    parser.add_argument(
        "--request-id",
        default=None,
        help="Identifiant ops.ingestion_run_requests a mettre a jour pendant l'execution.",
    )
    parser.add_argument(
        "--run-airbyte-sync",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Exécute Airbyte par défaut. Utiliser --no-run-airbyte-sync pour sauter cette étape.",
    )
    parser.add_argument(
        "--run-dbt-phase-2",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Exécute la phase dbt 2 par défaut. Utiliser --no-run-dbt-phase-2 pour la sauter.",
    )
    parser.add_argument(
        "--airbyte-connection-name",
        action="append",
        dest="airbyte_connection_names",
        default=None,
        help="Nom d'une connexion Airbyte cible. Répéter l'option pour plusieurs connexions.",
    )
    parser.add_argument(
        "--max-requests-per-run",
        type=int,
        default=1,
        help="Nombre maximal de requetes a claim et dispatcher pendant un run du poller.",
    )
    return parser


def main() -> None:
    args = _build_parser().parse_args()

    if args.flow_name == "dispatch-ingestion-requests":
        dispatch_ingestion_requests(
            max_requests_per_run=args.max_requests_per_run
        )
        return

    if args.flow_name == "requeue-stale-ingestion-requests":
        requeue_stale_ingestion_requests()
        return

    main_ingestion_flow(
        request_id=args.request_id,
        run_airbyte_sync_step=args.run_airbyte_sync,
        run_dbt_phase_2_step=args.run_dbt_phase_2,
        airbyte_connection_names=args.airbyte_connection_names,
    )


if __name__ == "__main__":
    main()
