"""Synthetic GitHub health responses; no real network, tokens, or model calls."""

import copy
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from tools.review_bot_health import (
    FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP, HealthReader, HealthUnavailable, MAX_BYTES, REPOSITORY, REVIEW_PATH,
    ROOT, RUNS_URL, WORKFLOW_PATH, WORKFLOW_URL, _NoRedirect, main, review, summarize,
)


NOW = datetime(2026, 11, 10, 8, tzinfo=timezone.utc)
TOKEN = "SYNTHETIC_NOT_A_CREDENTIAL"


def environment():
    return {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_TOKEN": TOKEN,
            "GITHUB_WORKFLOW_REF": REPOSITORY + "/" + REVIEW_PATH + "@refs/heads/main"}


def workflow(**changes):
    result = {"id": 99, "path": WORKFLOW_PATH, "state": "active"}
    result.update(changes)
    return result


def run(**changes):
    stamp = (NOW - timedelta(minutes=10)).isoformat()
    result = {"id": 123, "workflow_id": 99, "path": WORKFLOW_PATH, "head_branch": "main",
              "repository": {"full_name": REPOSITORY}, "status": "completed", "conclusion": "success",
              "run_attempt": 1, "head_sha": "a" * 40,
              "created_at": stamp, "run_started_at": stamp, "updated_at": stamp}
    result.update(changes)
    return result


def jobs(source=None, *, paused=False, marker=True, marker_name=FUNDING_PAUSED_STEP):
    source = run() if source is None else source
    steps = [
        {"name": name, "number": number, "status": "completed", "conclusion": conclusion}
        for name, number, conclusion in (
            ("Offline publication regressions", 6, "success"),
            ("Run bot", 7, "success"),
            (marker_name, 8, "success" if paused else "skipped"),
            ("Queue next automatic pass", 11, "skipped" if paused else "success"))
        if marker or name != marker_name]
    return {"total_count": 1, "jobs": [{
        "run_id": source["id"], "run_attempt": source["run_attempt"],
        "head_sha": source["head_sha"], "head_branch": "main", "name": "forecast_job",
        "run_url": ROOT + "/actions/runs/" + str(source["id"]),
        "status": "completed", "conclusion": source["conclusion"], "steps": steps}]}


class Reply:
    status = 200

    def __init__(self, data):
        self.raw = data if isinstance(data, bytes) else json.dumps(data).encode()

    def __enter__(self): return self
    def __exit__(self, *_args): return False
    def read(self, limit): return self.raw[:limit]


class Opener:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return Reply(reply)


class HealthTests(unittest.TestCase):
    def test_bounded_gets_separate_healthy_heartbeat_from_unknown_funding(self):
        opener = Opener(workflow(), {"total_count": 2, "workflow_runs": [
            run(), run(id=124, status="queued", conclusion=None, run_started_at=None)]}, jobs())
        result = review(environment(), opener=opener, now=NOW)
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["heartbeat_status"], "healthy")
        self.assertEqual(result["forecasting_availability"], "unknown")
        self.assertEqual(result["github_get_attempts"], 3)
        self.assertEqual(result["sample_counts"]["queued_or_waiting"], 1)
        self.assertEqual([call[0].full_url for call in opener.calls], [WORKFLOW_URL, RUNS_URL,
            ROOT + "/actions/runs/123/attempts/1/jobs?per_page=1"])
        self.assertTrue(all(request.get_method() == "GET" and request.data is None and timeout == 20
                            for request, timeout in opener.calls))
        self.assertNotIn(TOKEN, json.dumps(result))
        self.assertEqual(result["last_successful_run"]["run_id"], 123)

    def test_known_funding_pause_is_visible_and_does_not_claim_forecasting_recovery(self):
        for marker_name, reason in (("Forecast funding paused", "funding_policy"),
                                    ("Sponsored funding paused", "sponsored_credit_reserve")):
            with self.subTest(marker_name=marker_name):
                opener = Opener(workflow(), {"total_count": 1, "workflow_runs": [run()]},
                                jobs(paused=True, marker_name=marker_name))
                result = review(environment(), opener=opener, now=NOW)
                self.assertEqual(result["status"], "funding_paused")
                self.assertEqual(result["heartbeat_status"], "healthy")
                self.assertEqual(result["forecasting_availability"], "funding_paused")
                self.assertEqual(result["funding_evidence"], {"run_id": 123, "run_attempt": 1,
                    "status": "funding_paused", "reason": reason})
                self.assertEqual(result["warnings"], [])
                self.assertEqual(len(opener.calls), 3)
                with tempfile.TemporaryDirectory() as directory, patch("tools.review_bot_health.review", return_value=result):
                    output, summary = Path(directory) / "health.json", Path(directory) / "health.md"
                    with redirect_stdout(io.StringIO()) as stream:
                        self.assertEqual(main(["--output", str(output), "--summary", str(summary)]), 0)
                    self.assertEqual(json.loads(output.read_text())["status"], "funding_paused")
                    self.assertIn("forecasting availability", summary.read_text())
                    warning = next(line for line in stream.getvalue().splitlines() if line.startswith("::warning::"))
                    self.assertIn("not forecasting recovery", warning)
                    self.assertIn("funding policy", warning)
                    self.assertNotIn("sponsored", warning)

    def test_funding_pause_preserves_independent_heartbeat_failures(self):
        old = (NOW - timedelta(hours=4)).isoformat()
        source = run(created_at=old, updated_at=old, run_started_at=old)
        for marker_name in (FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP):
            with self.subTest(marker_name=marker_name):
                opener = Opener(workflow(), {"total_count": 1, "workflow_runs": [source]},
                                jobs(source, paused=True, marker_name=marker_name))
                result = review(environment(), opener=opener, now=NOW)
                self.assertEqual(result["status"], "warning")
                self.assertEqual(result["heartbeat_status"], "warning")
                self.assertEqual(result["forecasting_availability"], "funding_paused")
                self.assertIn("no_started_run_within_90_minutes", result["warnings"])
                self.assertIn("no_successful_run_within_3_hours_in_sample", result["warnings"])
                with tempfile.TemporaryDirectory() as directory, patch("tools.review_bot_health.review", return_value=result):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(main(["--output", str(Path(directory) / "health.json"),
                                               "--summary", str(Path(directory) / "health.md")]), 1)

    def test_absent_or_skipped_pause_marker_cannot_prove_funds_available(self):
        for envelope in (jobs(marker=False), jobs(), jobs(marker_name=LEGACY_FUNDING_PAUSED_STEP)):
            with self.subTest(marker=envelope):
                result = review(environment(), opener=Opener(workflow(),
                    {"total_count": 1, "workflow_runs": [run()]}, envelope), now=NOW)
                self.assertEqual(result["forecasting_availability"], "unknown")
                self.assertEqual(result["funding_evidence"]["status"], "unknown")
                self.assertNotIn("reason", result["funding_evidence"])

    def test_mixed_or_duplicate_pause_markers_fail_closed_even_when_skipped(self):
        for first_name in (FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP):
            for other_name in (FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP):
                for first_outcome, other_outcome in (("success", "success"), ("success", "skipped"),
                                                      ("skipped", "success"), ("skipped", "skipped")):
                    evidence = jobs(paused=first_outcome == "success", marker_name=first_name)
                    evidence["jobs"][0]["steps"].insert(3, {
                        "name": other_name, "number": 9, "status": "completed", "conclusion": other_outcome})
                    opener = Opener(workflow(), {"total_count": 1, "workflow_runs": [run()]}, evidence)
                    with self.subTest(first=(first_name, first_outcome), other=(other_name, other_outcome)), \
                            self.assertRaises(HealthUnavailable):
                        review(environment(), opener=opener, now=NOW)
                    self.assertEqual(len(opener.calls), 3)

    def test_incomplete_or_failed_current_and_legacy_markers_fail_closed(self):
        for marker_name in (FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP):
            for changes in ({"status": "in_progress"}, {"conclusion": None},
                            {"conclusion": "failure"}, {"conclusion": "cancelled"}):
                evidence = jobs(paused=True, marker_name=marker_name)
                evidence["jobs"][0]["steps"][2].update(changes)
                with self.subTest(marker_name=marker_name, changes=changes), self.assertRaises(HealthUnavailable):
                    review(environment(), opener=Opener(workflow(),
                        {"total_count": 1, "workflow_runs": [run()]}, evidence), now=NOW)

    def test_job_identity_and_pause_evidence_fail_closed(self):
        for change in ({"run_id": 124}, {"run_attempt": 2}, {"run_attempt": True},
                       {"head_sha": "b" * 40}, {"head_branch": "feature"},
                       {"run_url": "https://example.invalid/other-run"}, {"name": "other_job"},
                       {"status": "in_progress"}, {"conclusion": "failure"}):
            evidence = jobs(paused=True)
            evidence["jobs"][0].update(change)
            with self.subTest(change=change), self.assertRaises(HealthUnavailable):
                review(environment(), opener=Opener(workflow(),
                    {"total_count": 1, "workflow_runs": [run()]}, evidence), now=NOW)
        for kind in ("duplicate", "failed_marker", "failed_bot", "queued_successor", "wrong_order", "partial"):
            evidence = jobs(paused=True)
            steps = evidence["jobs"][0]["steps"]
            if kind == "duplicate":
                steps.append(copy.deepcopy(steps[2]))
            elif kind == "failed_marker":
                steps[2]["conclusion"] = "failure"
            elif kind == "failed_bot":
                steps[1]["conclusion"] = "failure"
            elif kind == "queued_successor":
                steps[3]["conclusion"] = "success"
            elif kind == "wrong_order":
                steps[2]["number"] = 6
            elif kind == "partial":
                evidence["total_count"] = 2
            with self.subTest(kind=kind), self.assertRaises(HealthUnavailable):
                review(environment(), opener=Opener(workflow(),
                    {"total_count": 1, "workflow_runs": [run()]}, evidence), now=NOW)

    def test_no_completed_run_avoids_jobs_read_and_startup_failure_stays_warning(self):
        opener = Opener(workflow(), {"total_count": 1, "workflow_runs": [
            run(status="queued", conclusion=None, run_started_at=None)]})
        result = review(environment(), opener=opener, now=NOW)
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(result["forecasting_availability"], "unknown")
        self.assertEqual(result["status"], "warning")
        source = run(conclusion="startup_failure")
        result = review(environment(), opener=Opener(workflow(),
            {"total_count": 1, "workflow_runs": [source]}, {"total_count": 0, "jobs": []}), now=NOW)
        self.assertEqual(result["status"], "warning")
        self.assertIn("latest_completed_run_failed", result["warnings"])

    def test_disabled_stale_and_failed_runs_have_actionable_warnings(self):
        stale = (NOW - timedelta(hours=4)).isoformat()
        for metadata, records, expected in (
            (workflow(state="disabled_manually"), [run()], "automatic_workflow_not_active"),
            (workflow(), [run(created_at=stale, updated_at=stale, run_started_at=stale)], "no_started_run_within_90_minutes"),
            (workflow(), [run(conclusion="failure")], "latest_completed_run_failed"),
            (workflow(), [], "no_successful_run_within_3_hours_in_sample"),
        ):
            with self.subTest(expected=expected):
                result = summarize(metadata, {"total_count": len(records), "workflow_runs": records}, now=NOW)
                self.assertEqual(result["status"], "warning")
                self.assertIn(expected, result["warnings"])

    def test_recent_sample_is_explicitly_partial_and_cancellations_are_not_failures(self):
        result = summarize(workflow(), {"total_count": 500, "workflow_runs": [
            run(), run(id=124, conclusion="cancelled", updated_at=NOW.isoformat())]}, now=NOW)
        self.assertTrue(result["sample"]["truncated"])
        self.assertEqual(result["sample"]["limit"], 100)
        self.assertEqual(result["sample_counts"]["failed"], 0)
        self.assertEqual(result["status"], "healthy")

    def test_transport_boundary_refuses_extra_gets_redirects_and_no_retry_after_failure(self):
        opener = Opener({}, {}, {})
        reader = HealthReader(TOKEN, opener=opener)
        with self.assertRaises(HealthUnavailable):
            reader.get("https://example.invalid/credential-leak")
        self.assertEqual(opener.calls, [])
        reader.get(WORKFLOW_URL)
        reader.get(RUNS_URL)
        with self.assertRaises(HealthUnavailable):
            reader.get(RUNS_URL)
        self.assertEqual(len(opener.calls), 2)
        reader.jobs(123, 1)
        self.assertEqual(len(opener.calls), 3)
        self.assertEqual(opener.calls[-1][0].full_url, ROOT + "/actions/runs/123/attempts/1/jobs?per_page=1")
        with self.assertRaises(HealthUnavailable):
            reader.jobs(124, 1)
        self.assertEqual(len(opener.calls), 3)
        with self.assertRaises(HealthUnavailable):
            _NoRedirect().redirect_request(None)
        for response in (urllib.error.URLError(TOKEN), b"x" * (MAX_BYTES + 1), b"not JSON"):
            failed = Opener(response)
            with self.subTest(response=type(response).__name__), self.assertRaises(HealthUnavailable) as caught:
                HealthReader(TOKEN, opener=failed).get(WORKFLOW_URL)
            self.assertEqual(len(failed.calls), 1)
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_jobs_transport_cannot_retry_or_read_foreign_attempt_inputs(self):
        opener = Opener({}, {}, urllib.error.URLError(TOKEN))
        reader = HealthReader(TOKEN, opener=opener)
        with self.assertRaises(HealthUnavailable):
            reader.jobs(123, 1)
        self.assertEqual(opener.calls, [])
        reader.get(WORKFLOW_URL)
        reader.get(RUNS_URL)
        for identity in ((True, 1), (123, False), ("123/../456", 1), (123, 0)):
            with self.subTest(identity=identity), self.assertRaises(HealthUnavailable):
                reader.jobs(*identity)
        with self.assertRaises(HealthUnavailable) as caught:
            reader.jobs(123, 1)
        self.assertNotIn(TOKEN, str(caught.exception))
        with self.assertRaises(HealthUnavailable):
            reader.jobs(123, 1)
        self.assertEqual(len(opener.calls), 3)

    def test_unapproved_workflow_context_is_rejected_before_any_get(self):
        for key, value in (("GITHUB_REF", "refs/pull/4/merge"), ("GITHUB_EVENT_NAME", "pull_request"),
                           ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_RUN_ATTEMPT", "2"),
                           ("GITHUB_WORKFLOW_REF", "other.yml@main")):
            env, opener = environment(), Opener()
            env[key] = value
            with self.subTest(key=key), self.assertRaises(HealthUnavailable):
                review(env, opener=opener, now=NOW)
            self.assertEqual(opener.calls, [])

    def test_malformed_or_foreign_run_cannot_report_healthy(self):
        for changes in ({"path": ".github/workflows/other.yaml"}, {"head_branch": "feature"},
                        {"repository": {"full_name": "other/repo"}}, {"run_started_at": None},
                        {"conclusion": None}, {"status": "unknown"},
                        {"run_attempt": True}, {"run_attempt": None}, {"head_sha": "short"},
                        {"updated_at": (NOW + timedelta(hours=1)).isoformat()}):
            with self.subTest(changes=changes), self.assertRaises(HealthUnavailable):
                summarize(workflow(), {"total_count": 1, "workflow_runs": [run(**changes)]}, now=NOW)


if __name__ == "__main__":
    unittest.main()
