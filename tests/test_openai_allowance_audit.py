"""Synthetic encrypted sidecar reads and sanitized audit workflow boundaries."""

import copy
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

from github_publication import GitHubContents, GitHubPublicationStore, GitHubStateError, JournalCodec
import openai_bridge_budget as budget
from tools import audit_openai_allowance_readonly as audit
from .test_github_publication import MemoryGitHub, METACULUS_KEY, GITHUB_KEY
from .test_openai_bridge_budget import MemoryStorage


NOW = datetime(2026, 12, 14, 21, tzinfo=timezone.utc)
DIGEST = "b" * 64


class AllowanceAuditTests(unittest.TestCase):
    def store(self, state=None, *, registered=True, sidecar=True):
        codec = JournalCodec(METACULUS_KEY, [audit.REPOSITORY, audit.STATE_BRANCH,
                                          audit.STATE_PATH, audit.STATE_SCOPE])
        server = MemoryGitHub(b"temporary synthetic fixture")
        contents = GitHubContents(audit.REPOSITORY, audit.STATE_BRANCH, audit.STATE_PATH,
                                  GITHUB_KEY, session=server)
        store = GitHubPublicationStore(contents, codec)
        storage = budget.GitHubBridgeStorage(store)
        manifest = {"version": 1, "resources": []}
        if registered:
            manifest[budget.MARKER] = storage._marker()
        server.files[audit.STATE_PATH] = codec.encode(json.dumps(manifest).encode())
        if sidecar:
            server.files[storage.contents.path] = codec.encode(json.dumps(
                budget._empty_state() if state is None else state).encode(), budget.RESOURCE)
        return store, server, storage.contents.path

    def recorded_state(self):
        memory = MemoryStorage()
        ledger = budget.OpenAIBridgeBudget(memory, clock=lambda: NOW)
        for post, model, input_bound, output_bound in (
            (47093, "gpt-4.1", 92_232, 8_192),
            (audit.FOCUS_POST_ID, "gpt-4.1", 92_232, 8_192),
            (audit.FOCUS_POST_ID, "gpt-4o-mini", 1_024, 16_384),
        ):
            handle = ledger.reserve(post, DIGEST, model, input_bound, output_bound)
            ledger.authorize_send(handle)
            ledger.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        handle = ledger.reserve(audit.FOCUS_POST_ID, DIGEST, "gpt-4o-mini", 1_024, 16_384)
        ledger.authorize_send(handle)
        ledger.abandon(handle)
        return copy.deepcopy(memory.state)

    def test_authenticated_counts_include_completed_and_uncertain_reservations_without_exports(self):
        state = self.recorded_state()
        store, server, sidecar = self.store(state)
        before = copy.deepcopy(server.files)
        with patch.object(budget.GitHubBridgeStorage, "initialize_once", side_effect=AssertionError("No initialize")):
            result = audit.audit_store(store, current=NOW)
        self.assertEqual((result["requests"], result["completed_requests"], result["unfinished_requests"]), (4, 3, 1))
        self.assertEqual(Decimal(result["reserved_usd"]), Decimal("0.519968"))
        self.assertEqual(Decimal(result["completed_receipt_estimate_usd"]), Decimal("0.0001245"))
        self.assertEqual(Decimal(result["completed_margin_usd"]), Decimal("0.0000249"))
        self.assertEqual(Decimal(result["unfinished_reserved_usd"]), Decimal("0.009984"))
        self.assertEqual(Decimal(result["accounted_usd"]), Decimal("0.0101334"))
        self.assertEqual(Decimal(result["remaining_usd"]), Decimal("9.9898666"))
        self.assertEqual(Decimal(result["admission_room_usd"]), Decimal("9.9878698"))
        self.assertEqual(result["blocked_post_count"], 1)
        self.assertTrue(result["focus_post"]["blocked_by_unfinished_reservation"])
        self.assertEqual(result["focus_post"]["unfinished_by_model"], {"gpt-4.1": 0, "gpt-4o-mini": 1})
        self.assertEqual(result["github_get_attempts"], 4)
        self.assertEqual(len(server.calls), 4)
        self.assertEqual(server.files, before)
        self.assertTrue(all(method == "GET" for method, _ in server.calls))
        serialized = json.dumps(result)
        for private in (METACULUS_KEY, GITHUB_KEY, DIGEST, "47093", sidecar, *state["requests"]):
            self.assertNotIn(private, serialized)
        self.assertFalse(result["provider_balance_verified"])

    def test_changed_second_read_is_rejected_without_writing(self):
        state = self.recorded_state()
        store, server, _ = self.store(state)
        server.stale_reads = [store.codec.encode(json.dumps(budget._empty_state()).encode(), budget.RESOURCE)]
        before = copy.deepcopy(server.files)
        with self.assertRaisesRegex(GitHubStateError, "changing sidecar"):
            audit.audit_store(store, current=NOW)
        self.assertEqual(len(server.calls), 4)
        self.assertEqual(server.files, before)
        self.assertTrue(all(method == "GET" for method, _ in server.calls))

    def test_missing_unregistered_corrupt_or_invalid_state_never_becomes_an_empty_allowance(self):
        cases = ["missing_manifest", "unregistered", "missing_sidecar", "corrupt", "wrong_price", "future_time"]
        for case in cases:
            with self.subTest(case=case):
                state = self.recorded_state()
                if case == "wrong_price":
                    next(iter(state["requests"].values()))["reserved_usd"] = "0"
                if case == "future_time":
                    row = next(iter(state["requests"].values()))
                    row["reserved_at"] = row["completed_at"] = "2026-12-15T21:00:00Z"
                store, server, sidecar = self.store(state, registered=case != "unregistered",
                                                    sidecar=case != "missing_sidecar")
                if case == "missing_manifest":
                    del server.files[audit.STATE_PATH]
                if case == "corrupt":
                    server.files[sidecar] = b"not an authenticated encrypted ledger"
                before = copy.deepcopy(server.files)
                with patch.object(budget.GitHubBridgeStorage, "initialize_once", side_effect=AssertionError("No initialize")), \
                     self.assertRaises((budget.OpenAIBridgeBudgetUnavailable, GitHubStateError)):
                    audit.audit_store(store, current=NOW)
                self.assertEqual(server.files, before)
                self.assertLessEqual(len(server.calls), 4)
                self.assertTrue(all(method == "GET" for method, _ in server.calls))

    def test_audit_and_preflight_agree_even_when_historical_bounds_exceed_cap(self):
        memory = MemoryStorage()
        ledger = budget.OpenAIBridgeBudget(memory, clock=lambda: NOW)
        for post in range(1, 42):
            handle = ledger.reserve(post, DIGEST, "gpt-4.1", 92_232, 8_192)
            ledger.authorize_send(handle)
            ledger.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        store, server, _ = self.store(memory.state)
        before = copy.deepcopy(server.files)
        live = audit.audit_store(store, current=NOW)
        status = ledger.preflight()
        for field in ("accounted_usd", "remaining_usd", "admission_room_usd", "reserved_usd"):
            self.assertEqual(status[field], live[field])
        self.assertEqual(Decimal(live["reserved_usd"]), Decimal("10.25"))
        self.assertEqual(Decimal(live["remaining_usd"]), Decimal("9.997048"))
        self.assertEqual(server.files, before)

    def test_expired_exhausted_campaign_can_be_audited_without_resetting_it(self):
        memory = MemoryStorage()
        ledger = budget.OpenAIBridgeBudget(memory, clock=lambda: NOW)
        for post in range(1, 35):
            bound = 92_232 if post <= 33 else 8_898
            handle = ledger.reserve(post, DIGEST, "gpt-4.1", bound, 8_192)
            ledger.authorize_send(handle)
            ledger.complete(handle, {"input_tokens": bound, "output_tokens": 8_192})
        with self.assertRaises(budget.OpenAIBridgeBudgetExhausted):
            ledger.preflight()
        store, server, _ = self.store(memory.state)
        before = copy.deepcopy(server.files)
        result = audit.audit_store(store, current=budget.ENDS_AT + timedelta(seconds=1))
        self.assertTrue(result["campaign_expired"])
        self.assertEqual(Decimal(result["accounted_usd"]), Decimal("9.9999984"))
        self.assertEqual(Decimal(result["remaining_usd"]), Decimal("0.0000016"))
        self.assertFalse(result["focus_post"]["seen_in_ledger"])
        self.assertEqual(server.files, before)

    def test_gate_blocks_writes_bodies_redirects_wrong_branch_and_fifth_attempt(self):
        store, _, _ = self.store()
        transport = Mock()
        gate = audit.GetOnlyBridgeSession(transport, store.contents)
        url = store.contents.url
        allowed = {"params": {"ref": audit.STATE_BRANCH}, "headers": store.contents.headers,
                   "timeout": (10, 30), "allow_redirects": False}
        bad = [(method, url, allowed) for method in ("POST", "PUT", "DELETE", "HEAD")]
        bad += [("GET", url + ".d/unapproved.enc", allowed),
                ("GET", "https://api.openai.com/v1/chat/completions", allowed),
                ("GET", url, {**allowed, "params": {"ref": "main"}}),
                ("GET", url, {**allowed, "allow_redirects": True}),
                ("GET", url, {**allowed, "json": {"unexpected": "body"}})]
        for method, target, kwargs in bad:
            with self.subTest(method=method, target=target), self.assertRaises(GitHubStateError):
                gate.request(method, target, **kwargs)
        transport.request.assert_not_called()
        for _ in range(4):
            gate.request("GET", url, **allowed)
        with self.assertRaises(GitHubStateError):
            gate.request("GET", url, **allowed)
        self.assertEqual(transport.request.call_count, 4)

    def approved_env(self):
        return {
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": audit.REPOSITORY,
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_WORKFLOW_REF": audit.REPOSITORY + "/" + audit.WORKFLOW + "@refs/heads/main",
            "METACULUS_PUBLICATION_BACKEND": "github",
            "METACULUS_PUBLICATION_STATE_BRANCH": audit.STATE_BRANCH,
            "METACULUS_PUBLICATION_STATE_PATH": audit.STATE_PATH,
            "METACULUS_PUBLICATION_SCOPE": audit.STATE_SCOPE,
            "VRCHCAB_APPROVE_OPENAI_ALLOWANCE_AUDIT": audit.APPROVAL,
            "GITHUB_TOKEN": GITHUB_KEY, "METACULUS_TOKEN": METACULUS_KEY,
        }

    def test_cli_failure_never_exports_untrusted_exception_or_credentials(self):
        private = "synthetic-provider-body-and-secret-do-not-print"
        with tempfile.TemporaryDirectory() as temp:
            output, summary = Path(temp) / "audit.json", Path(temp) / "summary.md"
            stdout, stderr = io.StringIO(), io.StringIO()
            env = {**self.approved_env(), "GITHUB_STEP_SUMMARY": str(summary)}
            with patch.dict("os.environ", env, clear=True), \
                 patch.object(audit, "configured_store", side_effect=RuntimeError(private)), \
                 redirect_stdout(stdout), redirect_stderr(stderr):
                result = audit.main(["--approved-readonly", "--output", str(output)])
            self.assertEqual(result, 1)
            self.assertEqual(json.loads(output.read_text())["status"], "failed_closed")
            exported = stdout.getvalue() + stderr.getvalue() + output.read_text() + summary.read_text()
            for value in (private, GITHUB_KEY, METACULUS_KEY, "Traceback"):
                self.assertNotIn(value, exported)

    def test_wrong_workflow_rerun_or_model_key_is_refused_before_any_store_access(self):
        for change in ({"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_REF": "refs/heads/another"},
                       {"GITHUB_EVENT_NAME": "schedule"}, {"GITHUB_WORKFLOW_REF": "another"},
                       {"VRCHCAB_OPENAI_BRIDGE_KEY": "synthetic-disallowed-model-key"},
                       {"VRCHCAB_APPROVE_OPENAI_ALLOWANCE_AUDIT": ""}):
            with self.subTest(change=change), patch.dict("os.environ", {**self.approved_env(), **change}, clear=True), \
                 patch.object(audit, "configured_store") as factory, redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(["--approved-readonly"]), 1)
                factory.assert_not_called()

    def test_workflow_binds_only_v2_decryption_secret_in_main_readonly_step(self):
        root = Path(__file__).resolve().parents[1]
        workflow = yaml.load((root / audit.WORKFLOW).read_text(), Loader=yaml.BaseLoader)
        production = yaml.load((root / ".github/workflows/run_bot_automatic.yaml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotEqual(workflow["concurrency"]["group"], production["concurrency"]["group"])
        self.assertEqual(workflow["concurrency"]["cancel-in-progress"], "false")
        job = workflow["jobs"]["audit"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        self.assertEqual(job["steps"][0]["with"]["persist-credentials"], "false")
        bindings = [step for step in job["steps"] if "secrets." in str(step)]
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]["env"]["METACULUS_TOKEN"], "${{ secrets.METACULUS_TOKEN_V2 }}")
        self.assertEqual(bindings[0]["env"]["GITHUB_TOKEN"], "${{ github.token }}")
        self.assertNotIn("secrets.VRCHCAB_OPENAI", str(workflow))
        self.assertNotIn("secrets.OPENAI", str(workflow))
        self.assertEqual(job["steps"][-1]["with"]["path"], "openai-allowance-audit.json")
