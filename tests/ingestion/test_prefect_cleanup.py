"""Purge sur une vraie base SQLite isolée, avec le schéma Prefect 3.8.7."""

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from contextlib import redirect_stdout

import sqlalchemy as sa
from prefect.server.database.configurations import AioSqliteConfiguration
from prefect.server.database.dependencies import temporary_database_interface
from prefect.server.database.interface import PrefectDBInterface
from prefect.server.database.orm_models import AioSqliteORMConfiguration
from prefect.server.database.query_components import AioSqliteQueryComponents
from prefect.server.schemas.states import StateType

from ingestion.prefect import cleanup_prefect_runs as cleanup


NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=20)
RECENT = NOW - timedelta(days=1)
CUTOFF = NOW - timedelta(days=14)


class CleanupDatabaseTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema_directory = tempfile.TemporaryDirectory()
        cls.schema_path = Path(cls.schema_directory.name) / "schema.db"

    @classmethod
    def tearDownClass(cls):
        cls.schema_directory.cleanup()

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        database_path = Path(self.directory.name) / "prefect.db"
        if self.schema_path.exists():
            shutil.copyfile(self.schema_path, database_path)
        self.db = PrefectDBInterface(
            database_config=AioSqliteConfiguration(
                connection_url=f"sqlite+aiosqlite:///{self.directory.name}/prefect.db",
            ),
            query_components=AioSqliteQueryComponents(),
            orm=AioSqliteORMConfiguration(),
        )
        self.engine = await self.db.engine()
        if not self.schema_path.exists():
            with temporary_database_interface(tmp_database_config=self.db.database_config):
                await self.db.create_db()
            # Réutiliser uniquement le schéma vide migré, jamais les données d'un test.
            with sqlite3.connect(database_path) as source, sqlite3.connect(self.schema_path) as target:
                source.backup(target)
        async with self.db.session_context(begin_transaction=True) as session:
            self.flow = self.db.Flow(name="cleanup-test")
            session.add(self.flow)
            await session.flush()
            self.flow_id = self.flow.id

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()

    async def run_row(self, *, state=StateType.COMPLETED, end=OLD, parent=None):
        async with self.db.session_context(begin_transaction=True) as session:
            run = self.db.FlowRun(
                flow_id=self.flow_id, name=str(uuid4()), state_type=state,
                start_time=OLD, end_time=end, parent_task_run_id=parent,
            )
            session.add(run)
            await session.flush()
            return run.id

    async def task_row(self, flow_id, *, state=StateType.COMPLETED, end=OLD):
        async with self.db.session_context(begin_transaction=True) as session:
            task = self.db.TaskRun(
                flow_run_id=flow_id, task_key=str(uuid4()), dynamic_key="0",
                state_type=state, start_time=OLD, end_time=end,
            )
            session.add(task)
            await session.flush()
            return task.id

    async def log_row(self, flow_id=None, *, task_id=None, timestamp=OLD):
        async with self.db.session_context(begin_transaction=True) as session:
            row = self.db.Log(
                flow_run_id=flow_id, task_run_id=task_id, name="test",
                level=20, timestamp=timestamp, message="diagnostic",
            )
            session.add(row)
            await session.flush()
            return row.id

    async def ids(self, model):
        async with self.db.session_context() as session:
            return set((await session.scalars(sa.select(model.id))).all())

    async def clean(self, **kwargs):
        with temporary_database_interface(tmp_database_config=self.db.database_config):
            return await cleanup.cleanup_old_runs_and_logs(db=self.db, now=NOW, **kwargs)

    async def test_default_simulation_only_executes_reads(self):
        run = await self.run_row()
        await self.task_row(run)
        await self.log_row(run)
        statements = []

        def capture(conn, cursor, statement, parameters, context, many):
            statements.append(statement.strip().split()[0].upper())

        sa.event.listen(self.engine.sync_engine, "before_cursor_execute", capture)
        try:
            result = await self.clean()
        finally:
            sa.event.remove(self.engine.sync_engine, "before_cursor_execute", capture)
        self.assertEqual(result["mode"], "dry-run")
        self.assertEqual(result["eligible_flow_runs"], 1)
        self.assertEqual(result["eligible_task_runs"], 1)
        self.assertEqual(result["eligible_run_logs"], 1)
        self.assertEqual(result["deleted_logs"], 0)
        self.assertFalse(set(statements) & {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP"})
        self.assertEqual(await self.ids(self.db.FlowRun), {run})

    async def test_terminal_states_purged_with_tasks_states_and_logs(self):
        for state in (StateType.COMPLETED, StateType.FAILED, StateType.CANCELLED, StateType.CRASHED):
            run = await self.run_row(state=state)
            task = await self.task_row(run)
            await self.log_row(run)
            await self.log_row(task_id=task)
            async with self.db.session_context(begin_transaction=True) as session:
                session.add(self.db.FlowRunState(flow_run_id=run, type=state, name=state.value))
                session.add(self.db.TaskRunState(task_run_id=task, type=state, name=state.value))
        result = await self.clean(dry_run=False)
        self.assertEqual(result["deleted_flow_runs"], 4)
        self.assertEqual(result["deleted_task_runs"], 4)
        self.assertEqual(result["deleted_logs"], 8)
        for model in (self.db.FlowRun, self.db.TaskRun, self.db.Log, self.db.FlowRunState, self.db.TaskRunState):
            self.assertEqual(await self.ids(model), set())
        self.assertEqual((await self.clean(dry_run=False))["deleted_flow_runs"], 0)

    async def test_active_unknown_recent_and_boundary_runs_are_preserved(self):
        preserved = set()
        for state in (StateType.RUNNING, StateType.PENDING, StateType.SCHEDULED, StateType.PAUSED, StateType.CANCELLING, None):
            preserved.add(await self.run_row(state=state))
        for end in (None, RECENT, CUTOFF):
            preserved.add(await self.run_row(end=end))
        for run in preserved:
            await self.log_row(run)
        self.assertEqual((await self.clean(dry_run=False))["deleted_flow_runs"], 0)
        self.assertEqual(await self.ids(self.db.FlowRun), preserved)
        self.assertEqual(len(await self.ids(self.db.Log)), len(preserved))

    async def test_active_or_recent_tasks_protect_terminal_parent(self):
        for state, end in [(StateType.RUNNING, None), (StateType.COMPLETED, RECENT), (None, None)]:
            run = await self.run_row()
            await self.task_row(run, state=state, end=end)
        self.assertEqual((await self.clean(dry_run=False))["deleted_flow_runs"], 0)

    async def test_live_subflow_protects_ancestors_and_their_logs(self):
        parent = await self.run_row()
        parent_task = await self.task_row(parent)
        child = await self.run_row(state=StateType.RUNNING, end=None, parent=parent_task)
        await self.log_row(parent)
        await self.clean(dry_run=False)
        self.assertEqual(await self.ids(self.db.FlowRun), {parent, child})
        self.assertEqual(len(await self.ids(self.db.Log)), 1)

    async def test_old_subflows_are_deleted_before_parents(self):
        parent = await self.run_row()
        task = await self.task_row(parent)
        child = await self.run_row(parent=task)
        first = await self.clean(dry_run=False, batch_size=1, max_batches=1)
        self.assertEqual(first["deleted_flow_runs"], 1)
        self.assertEqual(await self.ids(self.db.FlowRun), {parent})
        self.assertNotIn(child, await self.ids(self.db.FlowRun))
        self.assertEqual((await self.clean(dry_run=False))["deleted_flow_runs"], 1)

    async def test_orphan_retention_and_active_task_logs(self):
        run = await self.run_row(state=StateType.RUNNING, end=None)
        task = await self.task_row(run, state=StateType.RUNNING, end=None)
        protected = await self.log_row(task_id=task)
        recent = await self.log_row(timestamp=RECENT)
        await self.log_row()
        await self.log_row(uuid4())
        await self.log_row(task_id=uuid4())
        result = await self.clean(dry_run=False)
        self.assertEqual(result["eligible_orphan_logs"], 3)
        self.assertEqual(result["deleted_logs"], 3)
        self.assertEqual(await self.ids(self.db.Log), {protected, recent})

    async def test_batch_limits_and_repeat_runs(self):
        for _ in range(5):
            await self.run_row()
            await self.log_row()
        first = await self.clean(dry_run=False, batch_size=2, max_batches=1)
        self.assertEqual(first["deleted_flow_runs"], 2)
        self.assertEqual(first["deleted_logs"], 2)
        self.assertEqual((await self.clean(dry_run=False))["deleted_flow_runs"], 3)

    async def test_failed_delete_rolls_back_logs_and_runs(self):
        run = await self.run_row()
        log = await self.log_row(run)
        with patch.object(cleanup.flow_runs, "delete_flow_runs", side_effect=RuntimeError("failure")):
            with self.assertRaisesRegex(RuntimeError, "failure"):
                await self.clean(dry_run=False)
        self.assertEqual(await self.ids(self.db.FlowRun), {run})
        self.assertEqual(await self.ids(self.db.Log), {log})

    async def test_reject_invalid_settings_before_database_access(self):
        for kwargs in ({"days": 0}, {"batch_size": 0}, {"max_batches": 0}, {"batch_size": 1001}):
            with self.assertRaises(ValueError):
                await self.clean(**kwargs)
        with patch.object(cleanup, "version", return_value="3.9.0"):
            with self.assertRaisesRegex(RuntimeError, "Version Prefect non validée"):
                await self.clean()


class CleanupCliTests(unittest.TestCase):
    def test_explicit_apply_required_and_errors_return_nonzero(self):
        for argv, dry in [([], True), (["--dry-run"], True), (["--apply"], False)]:
            with patch.object(cleanup, "cleanup_old_runs_and_logs", new_callable=AsyncMock) as call:
                call.return_value = {"mode": "dry-run" if dry else "apply"}
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cleanup.main(argv), 0)
                self.assertEqual(json.loads(output.getvalue())["status"], "ok")
                self.assertEqual(call.call_args.kwargs["dry_run"], dry)
        with patch.object(cleanup, "cleanup_old_runs_and_logs", side_effect=RuntimeError("failure")):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cleanup.main([]), 1)

    def test_cron_is_user_crontab_with_absolute_python_and_explicit_apply(self):
        root = Path(__file__).resolve().parents[2]
        cron = (root / "ingestion/prefect/cleanup_crontab").read_text()
        dockerfile = (root / "ingestion/prefect/Dockerfile").read_text()
        self.assertIn("/usr/local/bin/python", cron)
        self.assertIn("--apply", cron)
        self.assertIn("crontab /opt/cleanup_crontab", dockerfile)
        self.assertNotIn("/etc/cron.d/cleanup_crontab", dockerfile)


if __name__ == "__main__":
    unittest.main()
