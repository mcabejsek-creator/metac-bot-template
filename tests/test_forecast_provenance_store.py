"""Offline telemetry boundaries, exact receipts, and frozen-report safety."""

import base64
import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

import forecast_provenance_store as provenance
from .support import LocalMetaculus, OfflineTestCase, app, question


NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
ENV = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": provenance.REPOSITORY,
       "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": provenance.WORKFLOW_REF,
       "GITHUB_RUN_ID": "12345", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
       "GITHUB_TOKEN": "synthetic-token"}
CONFIG = {"model_id": "openrouter/openai/gpt-4.1", "bot_version": "vrchcab-gpt41-v3"}
RECEIPT = {"post_id": 100, "question_id": 101, "forecast_at": "2026-11-30T12:00:01.000000Z",
           "source_run_id": 12345, "source_commit_sha": "a" * 40, **CONFIG}


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def ledger(records=()):
    return {"schema_version": 1, "repository": provenance.REPOSITORY,
            "evidence_basis": provenance.BASIS, "forecasts": list(records)}


class Response:
    def __init__(self, body, status=200):
        self.raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, limit): return self.raw[:limit]


class MemoryGitHub:
    """Emulates only the allowlisted Contents GET and conditional update."""

    def __init__(self, document=None, *, get_status=200, put_error=None, mutate_info=None):
        self.raw = json.dumps(ledger() if document is None else document).encode()
        self.calls = []
        self.get_status, self.put_error, self.mutate_info = get_status, put_error, mutate_info

    def open(self, request, timeout):
        self.calls.append(request)
        if timeout != 8:
            raise AssertionError("Unbounded request timeout")
        if request.method == "GET":
            if request.full_url != provenance.API_URL + "?ref=" + provenance.BRANCH:
                raise AssertionError("Unexpected read resource")
            info = {"path": provenance.PATH, "type": "file", "encoding": "base64",
                    "content": base64.b64encode(self.raw).decode(), "sha": provenance._blob_sha(self.raw)}
            if self.mutate_info: self.mutate_info(info)
            return Response(info, self.get_status)
        if request.method != "PUT" or request.full_url != provenance.API_URL:
            raise AssertionError("Unexpected write resource")
        body = json.loads(request.data)
        if body["branch"] != provenance.BRANCH or body["sha"] != provenance._blob_sha(self.raw):
            raise AssertionError("Missing branch or conditional revision")
        if self.put_error: raise self.put_error
        self.raw = base64.b64decode(body["content"], validate=True)
        return Response({"content": {"path": provenance.PATH, "sha": provenance._blob_sha(self.raw)}})


class StoreTests(unittest.TestCase):
    def test_conditional_append_preserves_exact_receipt_and_is_idempotent(self):
        remote = MemoryGitHub()
        first = provenance.ProvenanceStore(environ=ENV, opener=remote).append(RECEIPT)
        self.assertEqual(first, {"status": "recorded"})
        self.assertEqual(json.loads(remote.raw)["forecasts"], [RECEIPT])
        second = provenance.ProvenanceStore(environ=ENV, opener=remote).append(RECEIPT)
        self.assertEqual(second, {"status": "already_recorded"})
        self.assertEqual([call.method for call in remote.calls], ["GET", "PUT", "GET"])

    def test_identity_conflict_is_not_overwritten(self):
        remote = MemoryGitHub(ledger([{**RECEIPT, "source_commit_sha": "b" * 40}]))
        with self.assertRaisesRegex(provenance.ProvenanceStoreUnavailable, "conflicting_identity"):
            provenance.ProvenanceStore(environ=ENV, opener=remote).append(RECEIPT)
        self.assertEqual([call.method for call in remote.calls], ["GET"])

    def test_missing_or_invalid_state_is_never_created_or_replaced(self):
        bad_cases = [MemoryGitHub(get_status=404), MemoryGitHub({}),
            MemoryGitHub(mutate_info=lambda info: info.update(sha="b" * 40)),
            MemoryGitHub(mutate_info=lambda info: info.update(path="publication.enc")),
            MemoryGitHub(ledger([RECEIPT, RECEIPT]))]
        for remote in bad_cases:
            with self.subTest(remote=remote):
                with self.assertRaises(provenance.ProvenanceStoreUnavailable):
                    provenance.ProvenanceStore(environ=ENV, opener=remote).append(RECEIPT)
                self.assertEqual([call.method for call in remote.calls], ["GET"])

    def test_ambiguous_put_has_one_attempt_and_no_readback_or_retry(self):
        remote = MemoryGitHub(put_error=TimeoutError("synthetic"))
        store = provenance.ProvenanceStore(environ=ENV, opener=remote)
        with self.assertRaises(provenance.ProvenanceStoreUnavailable): store.append(RECEIPT)
        with self.assertRaises(provenance.ProvenanceStoreUnavailable): store.append(RECEIPT)
        self.assertEqual([call.method for call in remote.calls], ["GET", "PUT"])

    def test_full_ledger_does_not_discard_old_receipts(self):
        rows = [{**RECEIPT, "post_id": i + 1000} for i in range(provenance.MAX_ENTRIES)]
        remote = MemoryGitHub(ledger(rows))
        original = remote.raw
        with self.assertRaisesRegex(provenance.ProvenanceStoreUnavailable, "ledger_full"):
            provenance.ProvenanceStore(environ=ENV, opener=remote).append(RECEIPT)
        self.assertEqual(remote.raw, original)
        self.assertEqual(len(remote.calls), 1)

    def test_read_only_helper_and_failure_status_never_write(self):
        remote = MemoryGitHub(ledger([RECEIPT]))
        index = provenance.read_runtime_provenance(environ=ENV, opener=remote)
        self.assertEqual(index.status, "ready")
        self.assertEqual(len(index.records), 1)
        self.assertEqual([call.method for call in remote.calls], ["GET"])
        for env, status in (({}, "unavailable"), (ENV, "unavailable")):
            missing = MemoryGitHub(get_status=404)
            index = provenance.read_runtime_provenance(environ=env, opener=missing)
            self.assertEqual(index.status, status)
            self.assertEqual(index.source_statuses, [{"source": "runtime_ledger", "status": status}])
            self.assertLessEqual(len(missing.calls), 1)

    def test_redirect_size_and_total_deadline_bounds(self):
        with self.assertRaises(provenance.ProvenanceStoreUnavailable):
            provenance._NoRedirects().redirect_request(None, None, 302, "", {}, "https://other.invalid")
        remote = MemoryGitHub(mutate_info=lambda info: info.update(content="A" * (provenance.MAX_RESPONSE_BYTES + 1)))
        with self.assertRaisesRegex(provenance.ProvenanceStoreUnavailable, "response_too_large"):
            provenance.ProvenanceStore(environ=ENV, opener=remote).read()
        remote = MemoryGitHub()
        clock = iter([0, 21])
        with self.assertRaisesRegex(provenance.ProvenanceStoreUnavailable, "deadline_exceeded"):
            provenance.ProvenanceStore(environ=ENV, opener=remote, clock=lambda: next(clock)).read()
        self.assertEqual(remote.calls, [])

    def test_nested_json_stays_unknown_without_breaking_review(self):
        remote = MemoryGitHub()
        remote.raw = b"[" * 2000 + b"0" + b"]" * 2000
        index = provenance.read_runtime_provenance(environ=ENV, opener=remote)
        self.assertEqual(index.status, "invalid")
        self.assertEqual([call.method for call in remote.calls], ["GET"])

    def test_internal_request_cannot_write_another_branch_or_create_without_sha(self):
        for body in ({"branch": "main", "sha": "a" * 40, "message": "test", "content": "e30="},
                     {"branch": provenance.BRANCH, "message": "test", "content": "e30="}):
            remote = MemoryGitHub()
            store = provenance.ProvenanceStore(environ=ENV, opener=remote)
            store.read()
            with self.assertRaisesRegex(provenance.ProvenanceStoreUnavailable, "write_target_rejected"):
                store._request("PUT", body)
            self.assertEqual([call.method for call in remote.calls], ["GET"])

    def test_cancellation_after_get_prevents_a_detached_put(self):
        remote = MemoryGitHub()
        with patch.object(provenance, "check_blocking_cancelled", side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                provenance.ProvenanceStore(environ=ENV, opener=remote).append(RECEIPT)
        self.assertEqual([call.method for call in remote.calls], ["GET"])


class FreshMarkerTests(unittest.TestCase):
    def setUp(self):
        self.bot = types.SimpleNamespace()
        self.report = types.SimpleNamespace(question=types.SimpleNamespace(id_of_post=100, id_of_question=101))
        self.evidence = {"post_id": 100, "question_id": 101, "own_forecast_count": 1,
                         "forecast_at": RECEIPT["forecast_at"]}
        self.clock_patch = patch.object(provenance, "datetime", FrozenDateTime)
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)

    def test_only_main_first_attempt_automatic_configuration_is_enabled(self):
        for key, value in (("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_REF", "refs/heads/topic"),
                           ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_RUN_ATTEMPT", None),
                           ("GITHUB_WORKFLOW_REF", "other"), ("GITHUB_SHA", "invalid")):
            with self.subTest(key=key, value=value):
                self.assertFalse(provenance.enable_automatic_provenance(self.bot, **CONFIG,
                    environ={**ENV, key: value}))
        self.assertTrue(provenance.enable_automatic_provenance(self.bot, **CONFIG, environ=ENV))

    def test_exact_fresh_object_and_single_readback_get_one_receipt(self):
        provenance.enable_automatic_provenance(self.bot, **CONFIG, environ=ENV)
        provenance.remember_fresh_report(self.bot, self.report)
        remote = MemoryGitHub()
        result = provenance.record_automatic_provenance(self.bot, self.report, self.evidence, environ=ENV, opener=remote)
        self.assertEqual(result, {"status": "recorded"})
        self.assertEqual(json.loads(remote.raw)["forecasts"], [RECEIPT])
        result = provenance.record_automatic_provenance(self.bot, self.report, self.evidence, environ=ENV, opener=remote)
        self.assertEqual(result["reason"], "no_fresh_generation_evidence")
        self.assertEqual(len(remote.calls), 2)

    def test_restored_objects_and_old_or_ambiguous_readbacks_cannot_get_current_revision(self):
        variants = [(copy.deepcopy(self.report), self.evidence),
                    (self.report, {**self.evidence, "forecast_at": "2026-11-29T00:00:00Z"}),
                    (self.report, {**self.evidence, "own_forecast_count": 2}),
                    (self.report, {**self.evidence, "question_id": 102}),
                    (self.report, {**self.evidence, "forecast_at": None})]
        for report, evidence in variants:
            with self.subTest(evidence=evidence):
                provenance.enable_automatic_provenance(self.bot, **CONFIG, environ=ENV)
                provenance.remember_fresh_report(self.bot, self.report)
                remote = MemoryGitHub()
                result = provenance.record_automatic_provenance(self.bot, report, evidence, environ=ENV, opener=remote)
                self.assertEqual(result["status"], "skipped")
                self.assertEqual(remote.calls, [])

    def test_receipt_failure_stays_passive_and_consumes_the_marker(self):
        provenance.enable_automatic_provenance(self.bot, **CONFIG, environ=ENV)
        provenance.remember_fresh_report(self.bot, self.report)
        remote = MemoryGitHub(put_error=TimeoutError("synthetic private detail"))
        result = provenance.record_automatic_provenance(self.bot, self.report, self.evidence, environ=ENV, opener=remote)
        self.assertEqual(result, {"status": "skipped", "reason": "request_unavailable"})
        self.assertIsNone(self.bot._fresh_forecast_provenance)
        self.assertEqual([call.method for call in remote.calls], ["GET", "PUT"])


class PublicationMarkerTests(OfflineTestCase):
    async def test_actual_fresh_path_marks_returned_report_but_restart_restores_without_marker(self):
        self.model()
        sink = LocalMetaculus()
        bot = self.bot(publish_reports_to_metaculus=True, metaculus_client=sink)
        provenance.enable_automatic_provenance(bot, **CONFIG, environ=ENV)
        q = question("japanese_diet")
        fresh = await bot.forecast_question(q)
        self.assertIs(bot._fresh_forecast_provenance[0], fresh)
        restarted = self.bot(publish_reports_to_metaculus=True, metaculus_client=sink)
        provenance.enable_automatic_provenance(restarted, **CONFIG, environ=ENV)
        restored = await restarted.forecast_question(q)
        self.assertEqual(restored.model_dump(), fresh.model_dump())
        self.assertIsNone(restarted._fresh_forecast_provenance)
        self.assertEqual(len(sink.forecasts), 1)

    async def test_losing_prepare_race_returns_unmarked_frozen_report(self):
        self.model()
        bot = self.bot(publish_reports_to_metaculus=True)
        provenance.enable_automatic_provenance(bot, **CONFIG, environ=ENV)
        original = self.publication_store.prepare_for_run

        def another_runner_wins(key, report, operations, skip_previous, require_saved):
            original(key, report, operations, skip_previous, require_saved)
            return original(key, report, operations, skip_previous, require_saved)

        with patch.object(self.publication_store, "prepare_for_run", side_effect=another_runner_wins):
            restored = await bot.forecast_question(question("japanese_diet"))
        self.assertIsNot(bot._fresh_forecast_provenance[0], restored)
        remote = MemoryGitHub()
        result = provenance.record_automatic_provenance(bot, restored, {}, environ=ENV, opener=remote)
        self.assertEqual(result["reason"], "no_fresh_generation_evidence")
        self.assertEqual(remote.calls, [])

    async def test_optional_marker_failure_does_not_change_publication(self):
        self.model()
        sink = LocalMetaculus()
        bot = self.bot(publish_reports_to_metaculus=True, metaculus_client=sink)
        with patch.object(provenance, "remember_fresh_report", side_effect=RuntimeError("synthetic telemetry failure")):
            report = await bot.forecast_question(question("japanese_diet"))
        self.assertIsNotNone(report)
        self.assertEqual((len(sink.forecasts), len(sink.comments)), (1, 1))


class MainHookTests(OfflineTestCase):
    async def test_failed_or_timed_out_receipt_preserves_verified_success_and_cleanup(self):
        from runtime_limits import BlockingDeadlineExceeded

        for error in (RuntimeError("PRIVATE_TELEMETRY_DETAIL"),
                      BlockingDeadlineExceeded("PRIVATE_TELEMETRY_DETAIL")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "github-output"
                q = question("japanese_diet")
                report = types.SimpleNamespace(question=q)
                evidence = {"post_id": q.id_of_post, "question_id": q.id_of_question,
                            "own_forecast_count": 1}
                bot = self.bot(publish_reports_to_metaculus=True, research_reports_per_question=1)
                bot._llms["researcher"] = "perplexity-search"
                observed_outputs = []

                def fail_receipt(*args):
                    # The immediate-successor signal must already be durable
                    # before optional telemetry starts or times out.
                    observed_outputs.append(output.read_text())
                    raise error

                with patch.object(app, "BoundedPostReader", return_value=object()), \
                        patch.object(app, "scan_open_tournament", side_effect=[[q], []]), \
                        patch.object(app, "deduplicate_tournaments", side_effect=lambda a, b: (a, b)), \
                        patch.object(app, "select_one_automatic_candidate", return_value=([q], [])), \
                        patch.object(app, "select_automatic_publishable", AsyncMock(return_value=([q], []))), \
                        patch.object(app, "verify_sponsored_openrouter_credit", return_value={}), \
                        patch("fixed_search_research.FixedSearchClient.from_environment", return_value=object()), \
                        patch.object(bot, "forecast_questions", AsyncMock(return_value=[report])) as forecast, \
                        patch("automatic_publication_verification.verify_published_question", return_value=evidence) as verify, \
                        patch.object(provenance, "record_automatic_provenance", side_effect=fail_receipt) as record, \
                        patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(output)}), \
                        self.assertLogs(app.logger, level="WARNING") as logs:
                    result = await app.forecast_for_mode(bot, "tournament", automatic_one=True)
                self.assertEqual(observed_outputs, ["verified_forecasts=1\n"])
                self.assertEqual(output.read_text(), "verified_forecasts=1\n")
                self.assertEqual(len(result), 1)
                self.assertIs(result[0], report)
                self.assertIsNone(bot._fixed_search_client)
                forecast.assert_awaited_once()
                verify.assert_called_once_with(q)
                record.assert_called_once_with(bot, report, evidence)
                self.assertNotIn("PRIVATE_TELEMETRY_DETAIL", "\n".join(logs.output))
