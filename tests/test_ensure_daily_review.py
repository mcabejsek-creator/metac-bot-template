"""Stdlib-only tests for the read-only, in-place daily score fallback."""

from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, call, patch

from tools.ensure_daily_review import ATTEMPT, MARKER_LIMIT, PATH, SCORE, WORKFLOW_ID, ReviewReader, plan
from tools.recover_automatic_startup import CLOCK_BRANCH, CLOCK_PATH, REPOSITORY, WORKFLOW_PATH, RecoveryUnavailable


NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
DAY = "2026-12-16"
SHA = "a" * 40


class DailyReviewTests(unittest.TestCase):
    def setUp(self):
        self.env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": REPOSITORY,
                    "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_run",
                    "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{PATH}@refs/heads/main",
                    "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "654", "GITHUB_SHA": SHA}
        repo = {"full_name": REPOSITORY}
        self.wake = {"action": "completed", "repository": repo, "workflow_run": {
            "id": 999, "event": "push", "run_attempt": 1, "status": "completed",
            "conclusion": "success", "path": CLOCK_PATH, "head_branch": CLOCK_BRANCH,
            "repository": repo, "head_repository": repo, "actor": {"login": "mcabejsek-creator"},
        }}
        self.run = {"id": 12, "workflow_id": WORKFLOW_ID, "path": PATH, "head_branch": "main",
                    "head_sha": SHA, "event": "schedule", "run_attempt": 1,
                    "conclusion": "failure", "repository": repo, "head_repository": repo}
        self.name = SCORE + DAY
        self.artifact = {"name": self.name, "expired": False, "size_in_bytes": 110,
                         "workflow_run": {"id": 12, "head_sha": SHA, "head_branch": "main"}}
        self.reader = Mock(spec=ReviewReader)

    def check(self, now=NOW):
        return plan(self.env, event=self.wake, reader=self.reader, now=now)

    def test_normal_review_and_grace_period_require_no_github_reads(self):
        self.assertEqual(self.check(NOW.replace(hour=8)), ("before_daily_fallback_window", DAY))
        for event in ("push", "schedule", "workflow_dispatch"):
            self.env["GITHUB_EVENT_NAME"] = event
            self.assertEqual(self.check(), ("normal_review", DAY))
        self.reader.has_marker.assert_not_called()

    def test_saved_score_suppresses_duplicate_without_reading_forecasts(self):
        self.reader.has_marker.return_value = True
        self.assertEqual(self.check(), ("daily_score_already_saved", DAY))
        self.reader.has_marker.assert_called_once_with(SCORE + DAY)

    def test_missing_score_allows_only_in_place_work_and_persisted_attempt_blocks_replay(self):
        self.wake["workflow_run"].update(event="schedule", head_branch="main", path=WORKFLOW_PATH)
        persisted = set()
        self.reader.has_marker.side_effect = persisted.__contains__
        self.assertEqual(self.check(), ("score_in_this_run", DAY))
        persisted.add(ATTEMPT + DAY)  # Archived before the first authenticated outcome read.
        self.env["GITHUB_RUN_ID"] = "655"
        self.assertEqual(self.check(), ("daily_fallback_previously_attempted", DAY))
        self.assertEqual(self.reader.has_marker.call_args_list, [call(SCORE + DAY), call(ATTEMPT + DAY)] * 2)
        self.assertFalse(hasattr(ReviewReader, "dispatch"))

    def test_wrong_source_and_untrusted_checkout_are_denied_before_reads(self):
        self.wake["workflow_run"]["actor"] = {"login": "someone"}
        with self.assertRaises(RecoveryUnavailable):
            self.check()
        self.env["GITHUB_REF"] = "refs/heads/pr"
        with self.assertRaises(RecoveryUnavailable):
            self.check()
        self.reader.has_marker.assert_not_called()

    def test_receipt_from_completed_scoring_with_separate_health_failure_counts(self):
        reader = ReviewReader("synthetic")
        page = {"total_count": 1, "artifacts": [self.artifact]}
        with patch.object(reader, "_request", side_effect=[page, self.run]) as request:
            self.assertTrue(reader.has_marker(self.name))
            self.assertEqual(request.call_args_list, [
                call(f"/actions/artifacts?name={self.name}&per_page={MARKER_LIMIT}"),
                call("/actions/runs/12/attempts/1")])

    def test_foreign_revision_or_workflow_cannot_supply_a_receipt(self):
        reader = ReviewReader("synthetic")
        page = {"total_count": 1, "artifacts": [self.artifact]}
        for change in ({"workflow_id": 77, "path": WORKFLOW_PATH},
                       {"head_repository": {"full_name": "other/repo"}}, {"event": "pull_request"}):
            with self.subTest(change=change), patch.object(reader, "_request", side_effect=[page, dict(self.run, **change)]):
                self.assertFalse(reader.has_marker(self.name))
        for change in ({"head_sha": "b" * 40}, {"workflow_id": 77}, {"path": WORKFLOW_PATH},
                       {"head_branch": "feature"}):
            with self.subTest(change=change), patch.object(reader, "_request", side_effect=[page, dict(self.run, **change)]):
                with self.assertRaises(RecoveryUnavailable):
                    reader.has_marker(self.name)
        self.artifact["workflow_run"]["head_branch"] = "feature"
        with patch.object(reader, "_request", side_effect=[page, self.run]):
            with self.assertRaises(RecoveryUnavailable):
                reader.has_marker(self.name)
        with patch.object(reader, "_request", side_effect=[page, dict(self.run, head_branch="feature")]):
            self.assertFalse(reader.has_marker(self.name))

    def test_incomplete_or_malformed_receipt_lookup_blocks_scoring(self):
        reader = ReviewReader("synthetic")
        for page in ({"total_count": 1, "artifacts": []}, {"total_count": False, "artifacts": []},
                     {"total_count": 1, "artifacts": [{}]},
                     {"total_count": MARKER_LIMIT + 1, "artifacts": [self.artifact] * (MARKER_LIMIT + 1)}):
            with self.subTest(page=page), patch.object(reader, "_request", return_value=page):
                with self.assertRaises(RecoveryUnavailable):
                    reader.has_marker(self.name)

    def test_existing_attempt_with_incomplete_provenance_never_becomes_permission_to_score(self):
        reader = ReviewReader("synthetic")
        name = ATTEMPT + DAY
        item = dict(self.artifact, name=name)
        attempt = {"total_count": 1, "artifacts": [item]}
        no_score = {"total_count": 0, "artifacts": []}
        for key in ("workflow_id", "path", "head_repository", "repository", "event", "head_branch", "run_attempt"):
            broken = dict(self.run)
            del broken[key]
            with self.subTest(key=key), patch.object(reader, "_request", side_effect=[no_score, attempt, broken]):
                with self.assertRaises(RecoveryUnavailable):
                    plan(self.env, event=self.wake, reader=reader, now=NOW)
        item["workflow_run"] = {"id": 12, "head_sha": SHA}
        with patch.object(reader, "_request", side_effect=[no_score, attempt]):
            with self.assertRaises(RecoveryUnavailable):
                plan(self.env, event=self.wake, reader=reader, now=NOW)
