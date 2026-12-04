"""Rétention Prefect 3.8.7 ; simulation par défaut, sans démarrer d'API."""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
import json

import sqlalchemy as sa
from prefect.server.database.dependencies import provide_database_interface
from prefect.server.models import flow_runs
from prefect.server.schemas.states import TERMINAL_STATES


def eligible_runs(db, cutoff):
    """Feuilles terminées anciennes ; conserver parents et tâches encore utiles."""
    child = sa.orm.aliased(db.FlowRun)
    parent_task = sa.orm.aliased(db.TaskRun)
    has_child = (
        sa.select(child.id)
        .join(parent_task, child.parent_task_run_id == parent_task.id)
        .where(parent_task.flow_run_id == db.FlowRun.id)
        .exists()
    )
    protected_task = sa.select(db.TaskRun.id).where(
        db.TaskRun.flow_run_id == db.FlowRun.id,
        sa.or_(
            db.TaskRun.state_type.is_(None),
            db.TaskRun.state_type.not_in(TERMINAL_STATES),
            db.TaskRun.end_time.is_(None),
            db.TaskRun.end_time >= cutoff,
        ),
    ).exists()
    return sa.select(db.FlowRun.id).where(
        db.FlowRun.state_type.in_(TERMINAL_STATES),
        db.FlowRun.end_time < cutoff,
        ~has_child,
        ~protected_task,
    )


def orphan_logs(db, cutoff):
    """Logs anciens sans flow ni tâche existants ; préserver les tâches actives."""
    return sa.select(db.Log.id).where(
        db.Log.timestamp < cutoff,
        ~sa.select(db.FlowRun.id).where(db.FlowRun.id == db.Log.flow_run_id).exists(),
        ~sa.select(db.TaskRun.id).where(db.TaskRun.id == db.Log.task_run_id).exists(),
    )


def run_logs(db, ids):
    tasks = sa.select(db.TaskRun.id).where(db.TaskRun.flow_run_id.in_(ids))
    return sa.or_(db.Log.flow_run_id.in_(ids), db.Log.task_run_id.in_(tasks))


async def count(session, query):
    return await session.scalar(sa.select(sa.func.count()).select_from(query.subquery()))


async def cleanup_old_runs_and_logs(
    days=14, *, dry_run=True, batch_size=100, max_batches=10, db=None, now=None,
):
    """Compter ou supprimer par transactions bornées, via les API installées."""
    if days < 1 or not 1 <= batch_size <= 1000 or not 1 <= max_batches <= 1000:
        raise ValueError("days >= 1 ; batch_size et max_batches entre 1 et 1000")
    installed = version("prefect")
    if installed != "3.8.7":
        raise RuntimeError(f"Version Prefect non validée : {installed} (attendue : 3.8.7)")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now doit avoir un fuseau horaire")
    cutoff = now - timedelta(days=days)
    db = db or provide_database_interface()
    candidates = eligible_runs(db, cutoff)
    report = {
        "mode": "dry-run" if dry_run else "apply",
        "prefect_version": installed,
        "cutoff": cutoff.isoformat(),
        "batch_size": batch_size,
        "max_batches": max_batches,
    }
    # Aucune création/migration de base, aucun client susceptible de lancer une API.
    async with db.session_context() as session:
        report["eligible_flow_runs"] = await count(session, candidates)
        report["eligible_task_runs"] = await count(
            session, sa.select(db.TaskRun.id).where(db.TaskRun.flow_run_id.in_(candidates)),
        )
        report["eligible_run_logs"] = await count(
            session, sa.select(db.Log.id).where(run_logs(db, candidates)),
        )
        report["eligible_orphan_logs"] = await count(session, orphan_logs(db, cutoff))
    report.update(deleted_flow_runs=0, deleted_task_runs=0, deleted_logs=0)
    if dry_run:
        return report

    for _ in range(max_batches):
        # Prefect utilise BEGIN IMMEDIATE sur SQLite : la sélection et la purge
        # partagent le verrou d'écriture. Une erreur annule tout le lot.
        async with db.session_context(begin_transaction=True, with_for_update=True) as session:
            ids = list((await session.scalars(
                eligible_runs(db, cutoff).order_by(db.FlowRun.end_time, db.FlowRun.id)
                .limit(batch_size).with_for_update(skip_locked=True)
            )).all())
            if not ids:
                break
            tasks = await count(
                session, sa.select(db.TaskRun.id).where(db.TaskRun.flow_run_id.in_(ids)),
            )
            result = await session.execute(sa.delete(db.Log).where(run_logs(db, ids)))
            removed_logs = result.rowcount
            # Cette API gère aussi les slots de concurrence ; les FK suppriment
            # tâches et états. delete_task_runs n'existe pas dans Prefect 3.8.7.
            deleted = await flow_runs.delete_flow_runs(session=session, flow_run_ids=ids)
        report["deleted_flow_runs"] += len(deleted)
        report["deleted_task_runs"] += tasks
        report["deleted_logs"] += removed_logs

    for _ in range(max_batches):
        async with db.session_context(begin_transaction=True, with_for_update=True) as session:
            ids = list((await session.scalars(
                orphan_logs(db, cutoff).order_by(db.Log.timestamp, db.Log.id).limit(batch_size)
            )).all())
            if not ids:
                break
            result = await session.execute(sa.delete(db.Log).where(db.Log.id.in_(ids)))
        report["deleted_logs"] += result.rowcount
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--max-batches", type=int, default=10)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Simulation (défaut)")
    mode.add_argument("--apply", action="store_true", help="Autoriser les suppressions")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(cleanup_old_runs_and_logs(
            days=args.days, dry_run=not args.apply,
            batch_size=args.batch_size, max_batches=args.max_batches,
        ))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps({"status": "ok", **report}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
