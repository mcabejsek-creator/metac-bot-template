"""Stdlib-only checks for the fallback, including a failed health check after scoring."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, call, patch

from tools.ensure_daily_review import ARTIFACT, MAX_RUNS, PATH, ReviewAPI, ensure_daily_review
from tools.recover_automatic_startup import (
    CLOCK_BRANCH, CLOCK_PATH, RECOVERY_PATH, REPOSITORY, WORKFLOW_PATH, RecoveryUnavailable,
)


NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
SHA = "a" * 40


def envelope(key, rows):
    return {"total_count": len(rows), key: rows}


class DailyReviewTests(unittest.TestCase):
    def setUp(self):
        self.env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": REPOSITORY,
                    "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_run",
                    "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{RECOVERY_PATH}@refs/heads/main",
                    "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "654", "GITHUB_SHA": SHA}
        repo = {"full_name": REPOSITORY}
        self.wake = {"action": "completed", "repository": repo, "workflow_run": {
            "id": 999, "event": "push", "run_attempt": 1, "status": "completed",
            "conclusion": "success", "path": CLOCK_PATH, "head_branch": CLOCK_BRANCH,
            "repository": repo, "head_repository": repo, "actor": {"login": "mcabejsek-creator"},
        }}
        stamp = (NOW - timedelta(hours=4)).isoformat()
        self.run = {"id": 12, "workflow_id": 42, "path": PATH, "head_branch": "main",
                    "head_sha": SHA, "event": "schedule", "run_attempt": 1, "status": "completed",
                    "conclusion": "failure", "repository": repo, "head_repository": repo,
                    "created_at": stamp, "updated_at": stamp}
        self.steps = [{"name": name, "status": "completed", "conclusion": "success"} for name in
                      ("Review forecasts", "Confirm complete score inventory", "Keep the review")]
        self.steps.insert(2, {"name": "Review automatic operation", "status": "completed",
                              "conclusion": "failure"})
        self.artifact = {"name": ARTIFACT, "expired": False, "size_in_bytes": 110,
                         "workflow_run": {"id": 12, "head_sha": SHA, "head_branch": "main"}}
        self.api = Mock(spec=ReviewAPI)
        self.api.workflow.return_value = {"id": 42, "state": "active", "path": PATH}
        self.api.runs.return_value = envelope("workflow_runs", [self.run])
        self.api.jobs.return_value = envelope("jobs", [{"run_id": 12, "run_attempt": 1, "head_sha": SHA,
            "name": "review_job", "status": "completed", "steps": self.steps}])
        self.api.artifacts.return_value = envelope("artifacts", [self.artifact])

    def check(self, now=NOW):
        return ensure_daily_review(self.env, event=self.wake, api=self.api, now=now)

    def test_scored_and_saved_despite_separate_health_failure(self):
        self.assertEqual(self.check(), "daily_score_already_saved")
        self.api.dispatch.assert_not_called()

    def test_native_grace_disabled_workflow_and_active_run_do_not_dispatch(self):
        self.assertEqual(self.check(NOW.replace(hour=8)), "before_daily_fallback_window")
        self.api.workflow.assert_not_called()
        self.api.workflow.return_value["state"] = "disabled_manually"
        self.assertEqual(self.check(), "daily_review_disabled")
        self.api.runs.assert_not_called()
        self.api.workflow.return_value["state"] = "active"
        self.run.update(status="queued", conclusion=None)
        self.assertEqual(self.check(), "daily_review_active_or_recent")
        self.api.dispatch.assert_not_called()

    def test_missing_score_from_trusted_production_completion_starts_only_review(self):
        self.wake["workflow_run"].update(event="schedule", head_branch="main", path=WORKFLOW_PATH)
        self.api.runs.return_value = envelope("workflow_runs", [])
        self.assertEqual(self.check(), "one_readonly_daily_review_requested")
        self.assertEqual(self.api.runs.call_args_list, [call("2026-12-16")] * 2)
        self.api.dispatch.assert_called_once_with()
        api = ReviewAPI("synthetic")
        with patch.object(api, "_request") as request:
            api.dispatch()
            request.assert_called_once_with("/actions/workflows/review_bot.yaml/dispatches", dispatch=True)

    def test_health_only_archive_or_partial_inventory_cannot_suppress_recovery(self):
        self.steps[1]["conclusion"] = "failure"
        self.assertEqual(self.check(), "one_readonly_daily_review_requested")
        self.api.artifacts.assert_not_called()
        self.api.dispatch.assert_called_once_with()

    def test_missing_artifact_can_recover_but_an_unconfirmed_dispatch_is_never_replayed(self):
        self.api.artifacts.return_value = envelope("artifacts", [])
        self.api.dispatch.side_effect = RecoveryUnavailable("response lost")
        with self.assertRaises(RecoveryUnavailable):
            self.check()
        self.api.dispatch.assert_called_once_with()
        self.run.update(event="workflow_dispatch", actor={"login": "github-actions[bot]"})
        with self.assertRaisesRegex(RecoveryUnavailable, "already ran"):
            self.check()
        self.api.dispatch.assert_called_once_with()

    def test_bad_inventory_or_wrong_artifact_origin_prevents_dispatch(self):
        self.artifact["workflow_run"]["id"] = 33
        with self.assertRaises(RecoveryUnavailable):
            self.check()
        for rows, total in (([], 1), ([self.run, self.run], 2), ([self.run] * (MAX_RUNS + 1), MAX_RUNS + 1)):
            self.api.runs.return_value = {"workflow_runs": rows, "total_count": total}
            with self.subTest(total=total), self.assertRaises(RecoveryUnavailable):
                self.check()
        self.api.dispatch.assert_not_called()

    def test_wrong_source_and_untrusted_checkout_are_denied_before_reads(self):
        self.wake["workflow_run"]["actor"] = {"login": "someone"}
        with self.assertRaises(RecoveryUnavailable):
            self.check()
        self.env["GITHUB_REF"] = "refs/heads/pr"
        with self.assertRaises(RecoveryUnavailable):
            self.check()
        self.api.workflow.assert_not_called()

    def test_native_arrival_or_workflow_disable_before_dispatch_defers(self):
        empty = envelope("workflow_runs", [])
        self.api.runs.side_effect = [empty, envelope("workflow_runs", [self.run])]
        self.assertEqual(self.check(), "daily_review_inventory_changed")
        self.api.runs.side_effect = [empty, empty]
        enabled = self.api.workflow.return_value
        self.api.workflow.side_effect = [enabled, dict(enabled, state="disabled_manually")]
        self.assertEqual(self.check(), "daily_review_workflow_changed")
        self.api.dispatch.assert_not_called()
