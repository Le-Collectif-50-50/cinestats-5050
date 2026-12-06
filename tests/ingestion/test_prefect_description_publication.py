"""Publication des métadonnées après build, sans serveur Prefect ni base réelle."""

import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from prefect.cache_policies import NO_CACHE

from ingestion.prefect import flows


class DescriptionPublicationTests(unittest.TestCase):
    def test_publication_follows_successful_phase_two_build(self):
        calls = Mock()
        with patch.object(flows, "_run", calls.build), patch.object(
            flows, "publish_dbt_descriptions", calls.publish
        ):
            flows._run_dbt_phase_2_step()
        self.assertEqual([call[0] for call in calls.mock_calls], ["build", "publish"])
        self.assertEqual(calls.build.call_count, 1)
        self.assertEqual(
            calls.build.call_args.args[0][:4], ["dbt", "build", "--select", "+tag:phase2"]
        )

    def test_failed_build_never_publishes(self):
        with patch.object(
            flows, "_run", side_effect=subprocess.CalledProcessError(1, ["dbt", "build"])
        ), patch.object(flows, "publish_dbt_descriptions") as publish:
            with self.assertRaises(subprocess.CalledProcessError):
                flows._run_dbt_phase_2_step()
        publish.assert_not_called()

    def test_publication_failure_does_not_repeat_or_fail_successful_build(self):
        with patch.object(flows, "_run") as build, patch.object(
            flows,
            "publish_dbt_descriptions",
            side_effect=subprocess.TimeoutExpired(["dbt", "run-operation"], 300),
        ), patch.object(flows, "get_run_logger") as logger:
            flows._run_dbt_phase_2_step()
        build.assert_called_once()
        logger.return_value.exception.assert_called_once()
        self.assertIn("Relancer uniquement", logger.return_value.exception.call_args.args[0])

    def test_phase_one_has_no_publication(self):
        with patch.object(flows, "_run") as build, patch.object(
            flows, "publish_dbt_descriptions"
        ) as publish:
            flows._run_dbt_phase_1_step()
        build.assert_called_once()
        publish.assert_not_called()

    def test_task_uses_only_macro_and_isolates_build_artifacts(self):
        with patch.dict(os.environ, {"POSTGRES_DB": "cinestats-5050-db"}), patch.object(
            flows, "_run"
        ) as run:
            flows.publish_dbt_descriptions.fn()
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["dbt", "run-operation", "publish_descriptions"])
        args = json.loads(command[command.index("--args") + 1])
        self.assertEqual(args, {"expected_database": "cinestats-5050-db", "apply": True})
        self.assertNotIn("expected_count", args)
        self.assertEqual(
            command[command.index("--profiles-dir") + 1],
            str(flows.DBT_PROJECT_DIR / "profiles"),
        )
        target = Path(command[command.index("--target-path") + 1])
        logs = Path(command[command.index("--log-path") + 1])
        self.assertEqual(target.parent, logs.parent)
        self.assertNotEqual(target, flows.DBT_PROJECT_DIR / "target")
        self.assertFalse(target.parent.exists())
        self.assertEqual(run.call_args.kwargs["timeout_seconds"], 300)

    def test_database_required_before_any_subprocess(self):
        for value in ("", "  "):
            with self.subTest(value=value), patch.dict(
                os.environ, {"POSTGRES_DB": value}
            ), patch.object(flows, "_run") as run:
                with self.assertRaisesRegex(ValueError, "POSTGRES_DB requis"):
                    flows.publish_dbt_descriptions.fn()
            run.assert_not_called()

    def test_failed_publication_attempt_propagates_for_task_retry(self):
        with patch.dict(os.environ, {"POSTGRES_DB": "cinestats-5050-db"}), patch.object(
            flows,
            "_run",
            side_effect=subprocess.CalledProcessError(1, ["dbt", "run-operation"]),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                flows.publish_dbt_descriptions.fn()

    def test_task_retries_without_cached_results(self):
        self.assertEqual(flows.publish_dbt_descriptions.retries, 2)
        self.assertEqual(flows.publish_dbt_descriptions.retry_delay_seconds, 10)
        self.assertFalse(flows.publish_dbt_descriptions.persist_result)
        self.assertEqual(flows.publish_dbt_descriptions.cache_policy, NO_CACHE)


if __name__ == "__main__":
    unittest.main()
