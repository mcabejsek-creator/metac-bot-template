"""Offline startup recovery boundaries; no HTTP, credentials, models or sleeps."""

import copy
from datetime import datetime, timedelta, timezone
import json
import unittest
import urllib.error

from tools.recover_automatic_startup import (
    CLOCK_BRANCH, CLOCK_PATH, RATE_LIMIT_STEP, HOLD_INDEX_STEP,
    FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP, GitHub, RECOVERY_PATH, REPOSITORY, ROOT, RecoveryUnavailable,
    WORKFLOW, WORKFLOW_PATH, _NoRedirect, recover, recover_stale, ACTIVE, WAKE_PATHS, STALE_AFTER,
)


NOW = datetime(2026, 11, 11, 22, tzinfo=timezone.utc)


def environment():
    return {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_NAME": "workflow_run", "GITHUB_RUN_ID": "900",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_WORKFLOW_REF": REPOSITORY + "/" + RECOVERY_PATH + "@refs/heads/main"}


def record(**changes):
    stamp = (NOW - timedelta(minutes=2)).isoformat()
    result = {"id": 200, "workflow_id": 123, "path": WORKFLOW_PATH,
        "repository": {"full_name": REPOSITORY}, "head_repository": {"full_name": REPOSITORY},
        "head_branch": "main", "event": "workflow_dispatch", "run_attempt": 1,
        "status": "completed", "conclusion": "startup_failure",
        "created_at": stamp, "updated_at": stamp}
    result.update(changes)
    return result


def event():
    return {"action": "completed", "repository": {"full_name": REPOSITORY}, "workflow_run": record()}


class FakeGitHub:
    def __init__(self):
        self.source = record()
        self.jobs_result = {"total_count": 0, "jobs": []}
        self.runs = [record()]
        self.total = None
        self.gets, self.posts = [], 0
        self.dispatch_error = None
        self.active_hold = None

    def run(self, ident):
        self.gets.append(("run", ident))
        return copy.deepcopy(self.source)

    def jobs(self, ident):
        self.gets.append(("jobs", ident))
        return self.jobs_result

    def recent_runs(self):
        self.gets.append(("recent", None))
        return {"total_count": len(self.runs) if self.total is None else self.total,
                "workflow_runs": self.runs}

    def provider_hold(self, now, workflow_id):
        self.gets.append(("provider_hold", workflow_id))
        return self.active_hold

    def dispatch(self):
        self.posts += 1
        if self.dispatch_error:
            raise self.dispatch_error


class RecoveryTests(unittest.TestCase):
    def attempt(self, api, *, env=None, payload=None):
        return recover(environment() if env is None else env,
                       event=event() if payload is None else payload, api=api, now=NOW)

    def test_only_verified_jobless_startup_failure_requests_one_fresh_run(self):
        api = FakeGitHub()
        result = self.attempt(api)
        self.assertEqual(result["status"], "one_fresh_automatic_run_requested")
        self.assertEqual(result["ref"], "main")
        self.assertEqual(api.gets, [("run", 200), ("jobs", 200), ("provider_hold", 123), ("recent", None)])
        self.assertEqual(api.posts, 1)

    def test_wrong_context_event_or_source_never_dispatches(self):
        for key, value in (("GITHUB_REF", "refs/heads/feature"), ("GITHUB_RUN_ATTEMPT", "2"),
                ("GITHUB_EVENT_NAME", "push"), ("GITHUB_REPOSITORY", "other/repo"),
                ("GITHUB_WORKFLOW_REF", "other.yml@main")):
            env, api = environment(), FakeGitHub()
            env[key] = value
            with self.subTest(context=key), self.assertRaises(RecoveryUnavailable):
                self.attempt(api, env=env)
            self.assertEqual(api.gets, [])
            self.assertEqual(api.posts, 0)
        for changes in ({"conclusion": "failure"}, {"conclusion": "cancelled"},
                        {"run_attempt": 2}, {"head_branch": "feature"}):
            payload, api = event(), FakeGitHub()
            payload["workflow_run"].update(changes)
            with self.subTest(event=changes), self.assertRaises(RecoveryUnavailable):
                self.attempt(api, payload=payload)
            self.assertEqual(api.gets, [])
        future = (NOW + timedelta(hours=1)).isoformat()
        for changes in ({"id": 201}, {"path": ".github/workflows/test_bot.yaml"},
                {"repository": {"full_name": "other/repo"}}, {"head_repository": {"full_name": "fork/repo"}},
                {"conclusion": "success"}, {"run_attempt": 2},
                {"created_at": future, "updated_at": future}):
            api = FakeGitHub()
            api.source.update(changes)
            with self.subTest(source=changes), self.assertRaises(RecoveryUnavailable):
                self.attempt(api)
            self.assertEqual(api.posts, 0)

    def test_delayed_event_after_two_hour_outage_recovers_only_if_still_latest(self):
        old = (NOW - timedelta(hours=2)).isoformat()
        for newer in (False, True):
            api, payload = FakeGitHub(), event()
            api.source.update(created_at=old, updated_at=old)
            payload["workflow_run"].update(created_at=old, updated_at=old)
            api.runs = [copy.deepcopy(api.source)]
            if newer:
                api.runs.append(record(id=201, conclusion="success"))
            with self.subTest(newer=newer):
                result = self.attempt(api, payload=payload)
                self.assertEqual(result["status"], "newer_automatic_run_exists" if newer
                                 else "one_fresh_automatic_run_requested")
                self.assertEqual(api.posts, 0 if newer else 1)

    def test_even_one_job_or_unknown_job_count_refuses_recovery(self):
        for jobs in ({"total_count": 1, "jobs": [{"id": 12}]}, {"total_count": 1, "jobs": []},
                     {"total_count": False, "jobs": []}, {"jobs": []}):
            api = FakeGitHub()
            api.jobs_result = jobs
            with self.subTest(jobs=jobs), self.assertRaises(RecoveryUnavailable):
                self.attempt(api)
            self.assertEqual(api.posts, 0)

    def test_newer_run_blocks_dispatch_but_older_parent_can_finish_under_shared_lock(self):
        for newer in (record(id=201, status="queued", conclusion=None),
                      record(id=201, conclusion="success"), record(id=201)):
            api = FakeGitHub()
            api.runs.append(newer)
            self.assertEqual(self.attempt(api)["status"], "newer_automatic_run_exists")
            self.assertEqual(api.posts, 0)
        for state in ("in_progress", "queued", "pending", "waiting", "requested"):
            api = FakeGitHub()
            api.runs.append(record(id=199, status=state, conclusion=None))
            with self.subTest(older_parent_state=state):
                self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
                self.assertEqual(api.posts, 1)

    def test_third_startup_failure_in_hour_stops_storm_and_old_failures_expire(self):
        api = FakeGitHub()
        api.runs.extend([record(id=199), record(id=198)])
        result = self.attempt(api)
        self.assertEqual(result["status"], "startup_failure_hourly_limit")
        self.assertEqual(result["startup_failures_last_hour"], 3)
        self.assertEqual(api.posts, 0)
        old = (NOW - timedelta(hours=2)).isoformat()
        api.runs[-1].update(created_at=old, updated_at=old)
        self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
        self.assertEqual(api.posts, 1)

    def test_incomplete_recent_history_cannot_bypass_hourly_bound(self):
        for records, total in (([], 0), ([record(), record()], 2),
                               ([record()], 101), ([record(id=199)], 1)):
            api = FakeGitHub()
            api.runs, api.total = records, total
            with self.subTest(total=total, records=len(records)), self.assertRaises(RecoveryUnavailable):
                self.attempt(api)
            self.assertEqual(api.posts, 0)

    def test_dispatch_uncertainty_is_never_retried(self):
        api = FakeGitHub()
        api.dispatch_error = RecoveryUnavailable("Synthetic timeout")
        with self.assertRaises(RecoveryUnavailable):
            self.attempt(api)
        self.assertEqual(api.posts, 1)

    def test_transport_uses_fixed_main_dispatch_without_retry_or_redirect(self):
        class Reply:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *_args): return False
        class Opener:
            def __init__(self): self.calls, self.fail = [], False
            def open(self, request, timeout):
                self.calls.append((request, timeout))
                if self.fail:
                    raise urllib.error.URLError("SYNTHETIC_TOKEN")
                return Reply()
        opener = Opener()
        api = GitHub("SYNTHETIC_TOKEN", opener=opener)
        api.dispatch()
        request, timeout = opener.calls[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, ROOT + "/actions/workflows/" + WORKFLOW + "/dispatches")
        self.assertEqual(json.loads(request.data), {"ref": "main"})
        self.assertEqual(timeout, 20)
        opener.fail = True
        with self.assertRaises(RecoveryUnavailable) as caught:
            api.dispatch()
        self.assertNotIn("SYNTHETIC_TOKEN", str(caught.exception))
        self.assertEqual(len(opener.calls), 2)
        with self.assertRaises(RecoveryUnavailable):
            _NoRedirect().redirect_request(None)



class StaleGitHub(FakeGitHub):
    def __init__(self, conclusion="failure"):
        super().__init__()
        old = (NOW - timedelta(minutes=60)).isoformat()
        self.source = record(conclusion=conclusion, created_at=old, updated_at=old,
                             head_sha="a" * 40)
        self.runs = [copy.deepcopy(self.source)]
        self.workflow_result = {"id": 123, "path": WORKFLOW_PATH, "state": "active"}
        self.active = {}
        self.repo_active = {}
        self.final_runs = None
        self.final_workflow = None
        self.read_count = 0
        self.workflow_count = 0
        self.jobs_result = {"total_count": 1, "jobs": [{
            "run_id": 200, "name": "forecast_job", "status": "completed",
            "conclusion": conclusion, "steps": [
                {"name": name, "number": number, "status": "completed", "conclusion": outcome}
                for name, number, outcome in (
                    ("Offline publication regressions", 6, "success"),
                    ("Run bot", 7, "success"),
                    ("Queue next automatic pass", 10, conclusion))]}]}

    def workflow(self):
        self.gets.append(("workflow", None))
        self.workflow_count += 1
        return self.final_workflow if self.workflow_count > 1 and self.final_workflow is not None else self.workflow_result

    def recent_runs(self):
        self.read_count += 1
        if self.read_count > 1 and self.final_runs is not None:
            self.gets.append(("recent", None))
            return {"total_count": len(self.final_runs), "workflow_runs": self.final_runs}
        return super().recent_runs()

    def active_runs(self, status, *, repository_wide=False):
        if repository_wide:
            self.gets.append(("repo_active", status))
            return self.repo_active.get(status)
        self.gets.append(("active", status))
        return self.active.get(status, {"total_count": 0, "workflow_runs": []})


class StaleRecoveryTests(unittest.TestCase):
    def attempt(self, api, *, env=None, payload=None):
        if env is None:
            env = environment()
            env["GITHUB_EVENT_NAME"] = "schedule"
        return recover_stale(env, event=payload, api=api, now=NOW)

    def test_stalled_after_successful_bot_and_failed_successor(self):
        api = StaleGitHub()
        self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
        self.assertEqual(api.posts, 1)
        self.assertEqual(len(api.gets), 12)
        self.assertEqual(api.gets[-2:], [("recent", None), ("workflow", None)])

    def test_successful_run_with_no_later_run_can_recover(self):
        api = StaleGitHub("success")
        self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
        self.assertEqual(api.posts, 1)

    def clock_event(self):
        payload = event()
        payload["workflow_run"].update(
            id=700, event="push", path=CLOCK_PATH, head_branch=CLOCK_BRANCH,
            actor={"login": "mcabejsek-creator"}, conclusion="success",
            head_sha="b" * 40, artifacts_url="https://example.invalid/never-fetch")
        return payload

    def test_external_clock_only_wakes_main_and_uses_verified_production_id(self):
        api = StaleGitHub("success")
        result = self.attempt(api, env=environment(), payload=self.clock_event())
        self.assertEqual(result, {"status": "one_fresh_automatic_run_requested",
            "source_run_id": 200, "workflow": WORKFLOW, "ref": "main"})
        self.assertEqual(api.posts, 1)
        self.assertEqual(len(api.gets), 12)
        self.assertNotIn(700, [key for _, key in api.gets])

    def test_crossed_monitor_and_clock_events_fail_before_gets(self):
        for values in ({"head_branch": "main"}, {"event": "schedule"},
                       {"head_repository": {"full_name": "someone/fork"}},
                       {"repository": {"full_name": "someone/other"}},
                       {"path": WORKFLOW_PATH}, {"path": sorted(WAKE_PATHS)[0]},
                       {"conclusion": "failure"}, {"conclusion": "skipped"},
                       {"run_attempt": 2}, {"actor": {"login": "someone"}}, {"actor": None}):
            payload, api = self.clock_event(), StaleGitHub("success")
            payload["workflow_run"].update(values)
            with self.subTest(values=values), self.assertRaises(RecoveryUnavailable):
                self.attempt(api, env=environment(), payload=payload)
            self.assertEqual((api.gets, api.posts), ([], 0))
        env, api = environment(), StaleGitHub("success")
        env["GITHUB_REF"] = "refs/heads/" + CLOCK_BRANCH
        with self.assertRaises(RecoveryUnavailable):
            self.attempt(api, env=env, payload=self.clock_event())
        self.assertEqual((api.gets, api.posts), ([], 0))

    def test_clock_cannot_bypass_pause_failed_bot_active_or_recent_run(self):
        for case in ("paused", "failed_bot", "active", "recent", "newer"):
            api = StaleGitHub("failure" if case == "failed_bot" else "success")
            steps = api.jobs_result["jobs"][0]["steps"]
            if case == "paused":
                steps.insert(2, {"name": FUNDING_PAUSED_STEP, "number": 8,
                                 "status": "completed", "conclusion": "success"})
            elif case == "failed_bot":
                steps[1]["conclusion"] = "failure"
                steps[-1]["conclusion"] = "success"
            elif case == "active":
                api.active["queued"] = {"total_count": 1, "workflow_runs": [{}]}
            elif case == "recent":
                api.runs[0]["updated_at"] = (NOW - STALE_AFTER + timedelta(seconds=1)).isoformat()
            else:
                api.final_runs = [dict(api.source, id=201, updated_at=NOW.isoformat())]
            with self.subTest(case=case):
                result = self.attempt(api, env=environment(), payload=self.clock_event())
                self.assertNotEqual(result["status"], "one_fresh_automatic_run_requested")
                self.assertEqual(api.posts, 0)

    def test_funding_paused_process_never_recovers_even_if_queue_were_successful(self):
        for marker_name in ("Forecast funding paused", "Sponsored funding paused"):
            for queue_outcome in ("skipped", "success"):
                api = StaleGitHub("success")
                steps = api.jobs_result["jobs"][0]["steps"]
                steps[-1]["conclusion"] = queue_outcome
                steps.insert(2, {"name": marker_name, "number": 8,
                                 "status": "completed", "conclusion": "success"})
                with self.subTest(marker_name=marker_name, queue_outcome=queue_outcome):
                    self.assertEqual(self.attempt(api)["status"], "latest_job_not_safe_for_recovery")
                    self.assertEqual(api.posts, 0)
                    self.assertEqual(api.gets[-1], ("jobs", 200))

    def test_skipped_pause_marker_preserves_recovery_but_ambiguous_marker_blocks(self):
        for marker_name in (FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP):
            for kind in ("skipped", "duplicate", "failed", "incomplete"):
                api = StaleGitHub("success")
                steps = api.jobs_result["jobs"][0]["steps"]
                marker = {"name": marker_name, "number": 8,
                          "status": "completed", "conclusion": "skipped"}
                steps.insert(2, marker)
                if kind == "duplicate":
                    steps.insert(3, dict(marker, number=9))
                elif kind == "failed":
                    marker["conclusion"] = "failure"
                elif kind == "incomplete":
                    marker.update(status="in_progress", conclusion=None)
                with self.subTest(marker_name=marker_name, kind=kind):
                    self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested"
                                     if kind == "skipped" else "latest_job_not_safe_for_recovery")
                    self.assertEqual(api.posts, 1 if kind == "skipped" else 0)

    def test_mixed_pause_markers_cannot_authorize_recovery_even_when_both_skipped(self):
        for first_name, other_name in ((FUNDING_PAUSED_STEP, LEGACY_FUNDING_PAUSED_STEP),
                                       (LEGACY_FUNDING_PAUSED_STEP, FUNDING_PAUSED_STEP)):
            for first_outcome, other_outcome in (("skipped", "skipped"), ("skipped", "success"),
                                                  ("success", "skipped"), ("success", "success")):
                api = StaleGitHub("success")
                steps = api.jobs_result["jobs"][0]["steps"]
                steps[2:2] = [
                    {"name": first_name, "number": 8, "status": "completed", "conclusion": first_outcome},
                    {"name": other_name, "number": 9, "status": "completed", "conclusion": other_outcome}]
                with self.subTest(first=(first_name, first_outcome), other=(other_name, other_outcome)):
                    self.assertEqual(self.attempt(api)["status"], "latest_job_not_safe_for_recovery")
                    self.assertEqual(api.posts, 0)
                    self.assertEqual(api.gets[-1], ("jobs", 200))

    def test_recent_or_active_or_disabled_blocks(self):
        for kind in ("recent", "active", "disabled", "empty", "cancelled", "rerun"):
            api = StaleGitHub()
            if kind == "recent":
                api.runs[0]["updated_at"] = (NOW - STALE_AFTER + timedelta(seconds=1)).isoformat()
            elif kind == "active":
                api.runs[0].update(status="in_progress", conclusion=None)
            elif kind == "disabled":
                api.workflow_result["state"] = "disabled_manually"
            elif kind == "empty":
                api.runs = []
            elif kind == "cancelled":
                api.runs[0]["conclusion"] = "cancelled"
            elif kind == "rerun":
                api.runs[0]["run_attempt"] = 2
            with self.subTest(kind=kind):
                self.assertNotEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
                self.assertEqual(api.posts, 0)

    def test_older_active_run_outside_recent_page_blocks(self):
        for state in ACTIVE:
            api = StaleGitHub()
            api.active[state] = {"total_count": 1, "workflow_runs": [{"id": 1}]}
            self.assertEqual(self.attempt(api)["status"], "automatic_run_active")
            self.assertEqual(api.posts, 0)

    def test_failed_bot_or_offline_guard_never_recovers(self):
        for name in ("Run bot", "Offline publication regressions"):
            api = StaleGitHub()
            next(step for step in api.jobs_result["jobs"][0]["steps"] if step["name"] == name)["conclusion"] = "failure"
            self.assertEqual(self.attempt(api)["status"], "latest_job_not_safe_for_recovery")
            self.assertEqual(api.posts, 0)

    def test_jobless_startup_failure_after_stall_recovers(self):
        api = StaleGitHub("startup_failure")
        api.jobs_result = {"total_count": 0, "jobs": []}
        self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
        self.assertEqual(api.posts, 1)

    def test_latest_changed_during_reads_blocks(self):
        for kind in ("direct", "newer", "active", "disabled"):
            api = StaleGitHub()
            if kind == "direct":
                api.source["updated_at"] = (NOW - timedelta(minutes=50)).isoformat()
            elif kind == "newer":
                api.final_runs = [dict(api.runs[0], id=201), api.runs[0]]
            elif kind == "active":
                api.final_runs = [dict(api.runs[0], id=201, status="queued", conclusion=None), api.runs[0]]
            elif kind == "disabled":
                api.final_workflow = dict(api.workflow_result, state="disabled_manually")
            with self.subTest(kind=kind):
                self.assertNotEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
                self.assertEqual(api.posts, 0)

    def test_malformed_or_partial_inventory_denies(self):
        for kind in ("partial", "duplicate", "future", "active_count"):
            api = StaleGitHub()
            if kind == "partial":
                api.total = 101
            elif kind == "duplicate":
                api.runs.append(copy.deepcopy(api.runs[0]))
            elif kind == "future":
                api.runs[0]["updated_at"] = (NOW + timedelta(hours=1)).isoformat()
            elif kind == "active_count":
                api.active["queued"] = {"total_count": 1, "workflow_runs": []}
            with self.subTest(kind=kind), self.assertRaises(RecoveryUnavailable):
                self.attempt(api)
            self.assertEqual(api.posts, 0)

    def test_no_repeat_after_uncertain_dispatch(self):
        api = StaleGitHub()
        api.dispatch_error = RecoveryUnavailable("synthetic timeout")
        with self.assertRaises(RecoveryUnavailable):
            self.attempt(api)
        self.assertEqual(api.posts, 1)

    def test_count_only_requires_complete_independent_inventory_and_final_checks(self):
        for state in ACTIVE:
            api = StaleGitHub()
            api.active[state] = {"total_count": 1, "workflow_runs": []}
            other = record(id=3, workflow_id=7, path=RECOVERY_PATH, status=state)
            api.repo_active[state] = {"total_count": 1, "workflow_runs": [other]}
            with self.subTest(state=state):
                self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested")
                self.assertEqual(api.posts, 1)
                self.assertEqual(api.gets.count(("repo_active", state)), 1)
                self.assertEqual(api.gets[-2:], [("recent", None), ("workflow", None)])

    def test_repository_completion_cannot_hide_active_target_or_clear_bad_evidence(self):
        other = record(id=3, workflow_id=7, path=RECOVERY_PATH, status="queued")
        for rows, total, expected in (
            ([], 0, "one_fresh_automatic_run_requested"),
            ([record(status="queued")], 1, "automatic_run_active"),
            ([dict(other, path=WORKFLOW_PATH)], 1, "automatic_run_active"),
            ([dict(other, workflow_id=123)], 1, "automatic_run_active"),
            ([], 1, None), ([other], 101, None), ([other, other], 2, None),
            ([dict(other, head_branch="feature")], 1, None),
            ([dict(other, status="completed")], 1, None),
            ([dict(other, repository={})], 1, None), ([{}], 1, None),
            ([], True, None),
        ):
            api = StaleGitHub()
            api.active["queued"] = {"total_count": 1, "workflow_runs": []}
            api.repo_active["queued"] = {"total_count": total, "workflow_runs": rows}
            with self.subTest(rows=rows, total=total):
                if expected:
                    self.assertEqual(self.attempt(api)["status"], expected)
                else:
                    with self.assertRaises(RecoveryUnavailable):
                        self.attempt(api)
                self.assertEqual(api.posts, int(expected == "one_fresh_automatic_run_requested"))

    def test_zero_count_with_a_row_blocks_and_bad_count_never_authorizes(self):
        api = StaleGitHub()
        api.active["queued"] = {"total_count": 0, "workflow_runs": [{"id": 9}]}
        self.assertEqual(self.attempt(api)["status"], "automatic_run_active")
        self.assertEqual(api.posts, 0)
        api.active["queued"]["total_count"] = None
        with self.assertRaises(RecoveryUnavailable):
            self.attempt(api)
        self.assertEqual(api.posts, 0)

    def test_get_failure_is_not_retried(self):
        api = StaleGitHub()
        def unavailable():
            api.gets.append(("recent", None))
            raise RecoveryUnavailable("synthetic GET")
        api.recent_runs = unavailable
        with self.assertRaises(RecoveryUnavailable):
            self.attempt(api)
        self.assertEqual(api.gets, [("workflow", None), ("recent", None)])
        self.assertEqual(api.posts, 0)

    def test_untrusted_context_and_credentials_deny_before_reads(self):
        for key, val in (("GITHUB_REF", "refs/heads/feature"), ("GITHUB_RUN_ATTEMPT", "2"),
                         ("GITHUB_EVENT_NAME", "workflow_dispatch"), ("METACULUS_TOKEN", "fake"),
                         ("OPENROUTER_API_KEY", "fake"), ("VRCHCAB_OPENAI_TEST_KEY", "fake"),
                         ("VRCHCAB_OPENAI_BRIDGE_KEY", "fake")):
            api, env = StaleGitHub(), environment()
            env["GITHUB_EVENT_NAME"] = "schedule"
            env[key] = val
            with self.subTest(key=key), self.assertRaises(RecoveryUnavailable):
                self.attempt(api, env=env)
            self.assertEqual(api.gets, [])
            self.assertEqual(api.posts, 0)

    def throttled(self, *, minutes=60, cooldown_minutes=0):
        api = StaleGitHub("failure")
        timestamp = (NOW - timedelta(minutes=minutes)).isoformat()
        api.source.update(updated_at=timestamp, created_at=timestamp)
        for key in ("repository", "head_repository"):
            api.source[key]["id"] = 1234
        api.runs = [copy.deepcopy(api.source)]
        job = api.jobs_result["jobs"][0]
        job.update(run_attempt=1, head_sha=api.source["head_sha"])
        steps = job["steps"]
        steps[1]["conclusion"] = "failure"
        steps[2]["conclusion"] = "success"
        steps[2]["number"] = 13
        for number, (name, outcome) in enumerate((
                (HOLD_INDEX_STEP, "skipped"), (RATE_LIMIT_STEP, "success"), (FUNDING_PAUSED_STEP, "skipped"),
                ("Save encrypted comparison input after verified publication", "skipped"),
                ("Request isolated comparison for encrypted input", "skipped")), start=8):
            steps.insert(number - 6, {"name": name, "number": number, "conclusion": outcome,
                                      "status": "completed"})
        epoch = int((NOW + timedelta(minutes=cooldown_minutes)).timestamp())
        artifact = {"id": 19, "name": f"vrchcab-inventory-cooldown-v1-200-1-{epoch}",
                    "expired": False, "size_in_bytes": 175, "workflow_run": {
                        "id": 200, "repository_id": 1234, "head_repository_id": 1234,
                        "head_branch": "main", "head_sha": api.source["head_sha"]}}
        api.proof = {"total_count": 1, "artifacts": [artifact]}
        def artifacts(run_id):
            self.assertEqual(run_id, api.source["id"])
            api.gets.append(("artifacts", run_id))
            return api.proof
        api.artifacts = artifacts
        return api

    def test_first_marked_pre_effect_429_can_wake_only_after_both_clocks(self):
        for age, delay, expected in ((44, 0, "automatic_run_recent"),
                (45, 1, "inventory_rate_limit_cooldown"),
                (45, 0, "one_fresh_automatic_run_requested")):
            api = self.throttled(minutes=age, cooldown_minutes=delay)
            with self.subTest(age=age, delay=delay):
                result = self.attempt(api, env=environment(), payload=self.clock_event())
                self.assertEqual(result["status"], expected)
                self.assertEqual(api.posts, int(expected == "one_fresh_automatic_run_requested"))

    def test_ordinary_or_legacy_source_requires_consistent_absent_or_skipped_rate_limit_steps(self):
        for conclusion in ("success", "failure"):
            for state in ("both_skipped", "both_absent", "index_only", "marker_only", "index_success",
                          "marker_failed", "index_unknown", "index_incomplete", "duplicate_index",
                          "duplicate_marker", "wrong_order"):
                api = self.throttled()
                job = api.jobs_result["jobs"][0]
                job["conclusion"] = api.source["conclusion"] = api.runs[0]["conclusion"] = conclusion
                steps = job["steps"]
                by_name = {s["name"]: s for s in steps}
                by_name["Run bot"]["conclusion"] = "success"
                by_name["Queue next automatic pass"]["conclusion"] = conclusion
                index, marker = by_name[HOLD_INDEX_STEP], by_name[RATE_LIMIT_STEP]
                marker["conclusion"] = "skipped"
                if state in {"index_only", "both_absent"}:
                    steps.remove(marker)
                if state in {"marker_only", "both_absent"}:
                    steps.remove(index)
                if state == "index_success":
                    index["conclusion"] = "success"
                elif state == "marker_failed":
                    marker["conclusion"] = "failure"
                elif state == "index_unknown":
                    index["conclusion"] = None
                elif state == "index_incomplete":
                    index["status"] = "in_progress"
                elif state == "duplicate_index":
                    steps.append(dict(index))
                elif state == "duplicate_marker":
                    steps.append(dict(marker))
                elif state == "wrong_order":
                    index["number"], marker["number"] = marker["number"], index["number"]
                with self.subTest(conclusion=conclusion, state=state):
                    eligible = state in {"both_skipped", "both_absent"}
                    self.assertEqual(self.attempt(api)["status"], "one_fresh_automatic_run_requested"
                                     if eligible else "latest_job_not_safe_for_recovery")
                    self.assertEqual(api.posts, int(eligible))

    def test_explicit_header_requires_matching_completed_index_and_scoped_receipt(self):
        for state in ("complete", "index_gone_after_deadline", "index_gone_before_deadline",
                      "expired_index", "extra", "failed", "rerun_job", "other_revision"):
            api = self.throttled(cooldown_minutes=15 if state == "index_gone_before_deadline" else 0)
            job = api.jobs_result["jobs"][0]
            idx = next(s for s in job["steps"] if s["name"] == HOLD_INDEX_STEP)
            idx["conclusion"] = "skipped" if state == "extra" else "success"
            if state == "failed":
                idx["conclusion"] = "failure"
            if state == "rerun_job":
                job["run_attempt"] = 2
            if state == "other_revision":
                job["head_sha"] = "b" * 40
            if state not in {"index_gone_after_deadline", "index_gone_before_deadline"}:
                item = dict(api.proof["artifacts"][0], id=20, name="vrchcab-inventory-provider-hold-v1",
                            expired=(state == "expired_index"))
                api.proof["artifacts"].append(item)
                api.proof["total_count"] = 2
            with self.subTest(state=state):
                eligible = state in {"complete", "index_gone_after_deadline", "expired_index"}
                if state == "extra":
                    with self.assertRaises(RecoveryUnavailable):
                        self.attempt(api)
                else:
                    status = self.attempt(api)["status"]
                    if state == "index_gone_before_deadline":
                        self.assertEqual(status, "inventory_rate_limit_cooldown")
                    else:
                        self.assertEqual(status, "one_fresh_automatic_run_requested"
                                         if eligible else "latest_job_not_safe_for_recovery")
                self.assertEqual(api.posts, int(eligible))

    def test_rate_limit_outage_probes_back_off_and_remain_recoverable(self):
        for count, cooldown in ((2, 90), (3, 180), (4, 360), (6, 360)):
            for age in (cooldown - 1, cooldown):
                api = self.throttled(minutes=age)
                for offset in range(1, count):
                    old = (NOW - timedelta(minutes=age+offset)).isoformat()
                    api.runs.append(dict(copy.deepcopy(api.source), id=200-offset,
                                         created_at=old, updated_at=old))
                with self.subTest(count=count, age=age):
                    status = self.attempt(api)["status"]
                    self.assertEqual(status, "one_fresh_automatic_run_requested"
                                     if age == cooldown else "inventory_rate_limit_cooldown")
                    self.assertEqual(api.posts, int(age == cooldown))

    def test_ambiguous_marker_missing_pause_post_effects_and_other_failure_stay_closed(self):
        for kind in ("missing", "duplicate", "skipped", "funding_missing", "funding_paused",
                     "shadow", "unknown_failure", "order", "queue_failure", "bot_success"):
            api = self.throttled()
            steps = api.jobs_result["jobs"][0]["steps"]
            by_name = {s["name"]: s for s in steps}
            if kind == "missing":
                steps.remove(by_name[RATE_LIMIT_STEP])
            elif kind == "duplicate":
                steps.append(dict(by_name[RATE_LIMIT_STEP]))
            elif kind == "skipped":
                by_name[RATE_LIMIT_STEP]["conclusion"] = "skipped"
            elif kind == "funding_missing":
                steps.remove(by_name[FUNDING_PAUSED_STEP])
            elif kind == "funding_paused":
                by_name[FUNDING_PAUSED_STEP]["conclusion"] = "success"
            elif kind == "shadow":
                by_name["Save encrypted comparison input after verified publication"]["conclusion"] = "success"
            elif kind == "unknown_failure":
                steps.append({"name": "Other", "number": 20, "conclusion": "failure", "status": "completed"})
            elif kind == "order":
                by_name[RATE_LIMIT_STEP]["number"] = 2
            elif kind == "queue_failure":
                by_name["Queue next automatic pass"]["conclusion"] = "failure"
            elif kind == "bot_success":
                by_name["Run bot"]["conclusion"] = "success"
            with self.subTest(kind=kind):
                self.assertEqual(self.attempt(api)["status"], "latest_job_not_safe_for_recovery")
                self.assertNotIn(("artifacts", 200), api.gets)
                self.assertEqual(api.posts, 0)

    def test_foreign_partial_or_ambiguous_deadline_never_authorizes_a_new_pass(self):
        for kind in ("origin", "sha", "branch", "repo", "attempt", "epoch", "early",
                     "expired", "empty", "duplicate", "partial", "invalid_size"):
            api = self.throttled()
            item = api.proof["artifacts"][0]
            if kind in ("origin", "sha", "branch", "repo"):
                key, value = {"origin": ("id", 199), "sha": ("head_sha", "c"*40),
                              "branch": ("head_branch", "other"),
                              "repo": ("head_repository_id", 4321)}[kind]
                item["workflow_run"][key] = value
            elif kind == "attempt":
                item["name"] = item["name"].replace("-200-1-", "-200-2-")
            elif kind == "epoch":
                item["name"] += "0"
            elif kind == "early":
                item["name"] = "vrchcab-inventory-cooldown-v1-200-1-1000000000"
            elif kind == "expired":
                item["expired"] = True
            elif kind == "empty":
                api.proof = {"artifacts": [], "total_count": 0}
            elif kind == "duplicate":
                api.proof["artifacts"].append(dict(item))
                api.proof["total_count"] = 2
            elif kind == "partial":
                api.proof["total_count"] = 2
            elif kind == "invalid_size":
                item["size_in_bytes"] = 0
            with self.subTest(kind=kind), self.assertRaises(RecoveryUnavailable):
                self.attempt(api)
            self.assertEqual(api.posts, 0)

    def test_older_provider_hold_blocks_stale_or_immediate_recovery_after_newer_run(self):
        for conclusion in ("success", "failure", "startup_failure", "throttled", "immediate"):
            api = (self.throttled() if conclusion == "throttled"
                   else FakeGitHub() if conclusion == "immediate" else StaleGitHub(conclusion))
            if conclusion == "startup_failure":
                api.jobs_result = {"total_count": 0, "jobs": []}
            api.active_hold = int(NOW.timestamp()) + 7200
            with self.subTest(conclusion=conclusion):
                result = (recover(environment(), event=event(), api=api, now=NOW)
                          if conclusion == "immediate" else self.attempt(api))
                self.assertEqual(result["status"], "provider_retry_after_active")
                self.assertEqual(api.gets[-1], ("provider_hold", 123))
                self.assertEqual(api.posts, 0)

    def test_scheduled_monitor_wakeup_not_manual_or_production(self):
        for path in WAKE_PATHS:
            api, payload = StaleGitHub(), event()
            payload["workflow_run"].update(path=path, event="schedule", conclusion="success")
            self.assertEqual(self.attempt(api, env=environment(), payload=payload)["status"],
                             "one_fresh_automatic_run_requested")
            self.assertEqual(api.posts, 1)
        for changes in ({"path": WORKFLOW_PATH}, {"event": "workflow_dispatch"},
                        {"head_branch": "feature"}, {"run_attempt": 2},
                        {"head_repository": {"full_name": "fork/repo"}}):
            api, payload = StaleGitHub(), event()
            payload["workflow_run"].update(path=sorted(WAKE_PATHS)[0], event="schedule", conclusion="failure")
            payload["workflow_run"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(RecoveryUnavailable):
                self.attempt(api, env=environment(), payload=payload)
            self.assertEqual(api.gets, [])
            self.assertEqual(api.posts, 0)


if __name__ == "__main__":
    unittest.main()
