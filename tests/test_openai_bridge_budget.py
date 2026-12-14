"""Offline failure/restart/concurrency checks for the finite OpenAI bridge."""

import copy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import threading
import time
import unittest

import openai_bridge_budget as bridge
from github_publication import StateConflict
from tests.test_github_publication import GitHubTestCase, PATH


NOW = datetime(2026, 12, 14, 21, 0, tzinfo=timezone.utc)
DIGEST = "a" * 64


class MemoryStorage:
    def __init__(self):
        self.state = bridge._empty_state()
        self.revision = 0
        self.save_calls = 0
        self.lose_ack = None
        self.fail_read = False
        self.load_barrier = None
        self.save_entered = None
        self.save_release = None
        self.lock = threading.Lock()

    def load(self):
        with self.lock:
            if self.fail_read:
                raise RuntimeError("Synthetic secret must not escape: fake-provider-key")
            value = copy.deepcopy(self.state), str(self.revision)
        if self.load_barrier is not None:
            self.load_barrier.wait(timeout=3)
        return value

    def save(self, state, sha):
        if self.save_entered is not None:
            self.save_entered.set()
            if not self.save_release.wait(timeout=3):
                raise RuntimeError("Synthetic blocked checkpoint timed out")
        with self.lock:
            self.save_calls += 1
            fault, self.lose_ack = self.lose_ack, None
            if fault == "before":
                raise RuntimeError("Synthetic unacknowledged PUT: fake-provider-key")
            if sha != str(self.revision):
                raise StateConflict("Synthetic competing runner")
            self.state = copy.deepcopy(state)
            self.revision += 1
            if fault == "after":
                raise RuntimeError("Synthetic committed PUT with lost acknowledgement: fake-provider-key")


class BridgeBudgetTests(unittest.TestCase):
    def setUp(self):
        self.storage = MemoryStorage()
        self.now = NOW
        self.budget = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: self.now)

    def reserve(self, post_id=10, *, budget=None, input_tokens=92_232):
        # A $0.25 worst-case GPT-4.1 reservation at the fixed policy prices.
        return (budget or self.budget).reserve(post_id, DIGEST, "gpt-4.1", input_tokens, 8_192)

    def spend(self, post_id=10, *, budget=None, input_tokens=92_232):
        budget = budget or self.budget
        handle = self.reserve(post_id, budget=budget, input_tokens=input_tokens)
        budget.authorize_send(handle)
        cost = budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        self.assertEqual(cost, Decimal("0.00006"))
        return handle

    def test_construction_and_price_estimate_do_not_touch_state(self):
        self.assertEqual(self.storage.revision, 0)
        self.assertEqual(bridge.model_priced_cost("gpt-4.1", 101_024, 8_192), Decimal("0.267584"))
        self.assertEqual(bridge.model_priced_cost("gpt-4o-mini", 101_024, 16_384), Decimal("0.024984"))
        self.assertEqual(self.storage.revision, 0)

    def test_reservation_exists_before_single_use_send_permission(self):
        handle = self.reserve()
        self.assertEqual(self.storage.state["requests"][handle.request_id]["state"], "reserved")
        self.assertEqual(handle.reserved_usd, "0.25")
        self.budget.authorize_send(handle)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.authorize_send(handle)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.reserve()
        self.assertEqual(self.storage.save_calls, 1)

    def test_complete_keeps_full_reservation_across_restart_and_new_month(self):
        self.now = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
        handle = self.spend()
        row = self.storage.state["requests"][handle.request_id]
        self.assertEqual(row["reserved_usd"], "0.25")
        self.assertEqual(row["usage"]["uncached_estimate_usd"], "0.00006")
        self.now += timedelta(minutes=2)
        restarted = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: self.now)
        status = restarted.preflight(10)
        self.assertEqual(Decimal(status["reserved_usd"]), Decimal("0.25"))
        self.assertEqual(Decimal(status["remaining_usd"]), Decimal("9.75"))
        self.assertEqual(status["blocked_post_ids"], [])
        restarted.assert_publishable(10)

    def test_same_prompt_still_gets_independent_paid_sample_reservations(self):
        first = self.spend()
        second = self.spend()
        self.assertNotEqual(first.request_id, second.request_id)
        self.assertEqual(first.request_digest, second.request_digest)
        self.assertEqual(Decimal(self.budget.preflight()["reserved_usd"]), Decimal("0.50"))

    def test_uncertain_request_remains_spent_and_quarantined_after_restart(self):
        handle = self.reserve()
        self.budget.authorize_send(handle)
        self.budget.abandon(handle)
        self.now += timedelta(days=14)
        restarted = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: self.now)
        self.assertEqual(restarted.preflight()["blocked_post_ids"], [10])
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.reserve(budget=restarted)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            restarted.assert_publishable(10)
        self.reserve(11, budget=restarted)
        self.assertEqual(Decimal(restarted.preflight()["reserved_usd"]), Decimal("0.50"))

    def test_lost_reservation_ack_never_issues_permit_even_if_put_committed(self):
        for fault in ("before", "after"):
            with self.subTest(fault=fault):
                storage = MemoryStorage()
                budget = bridge.OpenAIBridgeBudget(storage, clock=lambda: NOW)
                storage.lose_ack = fault
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable) as caught:
                    self.reserve(budget=budget)
                self.assertNotIn("fake-provider-key", str(caught.exception))
                with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
                    self.reserve(budget=budget)
                restarted = bridge.OpenAIBridgeBudget(storage, clock=lambda: NOW)
                status = restarted.preflight()
                self.assertEqual(status["blocked_post_ids"], [10] if fault == "after" else [])
                self.assertEqual(len(storage.state["requests"]), 1 if fault == "after" else 0)

    def test_lost_completion_ack_blocks_current_post_and_never_refunds(self):
        handle = self.reserve()
        self.budget.authorize_send(handle)
        self.storage.lose_ack = "after"
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        self.assertEqual(self.storage.state["requests"][handle.request_id]["state"], "complete")
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.assert_publishable(10)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.reserve()
        self.assertEqual(Decimal(self.budget.preflight()["reserved_usd"]), Decimal("0.25"))

    def test_invalid_or_unissued_or_reused_handles_never_complete(self):
        handle = self.reserve()
        for invalid in (None, replace(handle), replace(handle, post_id=11)):
            with self.subTest(invalid=invalid):
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.budget.authorize_send(invalid)
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        self.budget.authorize_send(handle)
        self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.budget.authorize_send(handle)
        self.assertEqual(self.storage.save_calls, 2)

    def test_invalid_usage_never_clears_the_durable_reservation(self):
        handle = self.reserve()
        self.budget.authorize_send(handle)
        for usage in (
            {}, {"input_tokens": 10, "output_tokens": 5, "extra": 1},
            {"input_tokens": True, "output_tokens": 5},
            {"input_tokens": 10, "output_tokens": 8_193},
            {"input_tokens": 92_233, "output_tokens": 5},
            {"input_tokens": -1, "output_tokens": 5},
            {"input_tokens": 10, "output_tokens": float("nan")},
        ):
            with self.subTest(usage=usage):
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.budget.complete(handle, usage)
        self.assertEqual(self.storage.state["requests"][handle.request_id]["state"], "reserved")
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.assert_publishable(10)

    def test_fixed_cap_refuses_next_post_and_completed_last_forecast_can_publish(self):
        for post_id in range(1, 41):
            self.spend(post_id)
        self.assertEqual(sum(Decimal(r["reserved_usd"]) for r in self.storage.state["requests"].values()), Decimal("10"))
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.reserve(41)
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.budget.preflight()
        self.budget.assert_publishable(40)
        self.assertEqual(len(self.storage.state["requests"]), 40)

    def test_start_preflight_stops_before_search_when_primary_request_cannot_fit(self):
        for post_id in range(1, 40):
            self.spend(post_id)
        # $0.20 leaves $0.05, below the minimum bounded primary call $0.067584.
        self.spend(40, input_tokens=67_232)
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.budget.preflight(41)
        self.budget.assert_publishable(40)
        self.assertEqual(bridge.MIN_PRIMARY_REQUEST_RESERVE_USD, Decimal("0.067584"))

    def test_shared_manager_concurrency_cannot_overspend(self):
        def attempt(post_id):
            try:
                self.spend(post_id)
                return "complete"
            except bridge.OpenAIBridgeBudgetExhausted:
                return "exhausted"
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(1, 46)))
        self.assertEqual(results.count("complete"), 40)
        self.assertEqual(results.count("exhausted"), 5)
        self.assertEqual(len(self.storage.state["requests"]), 40)
        self.assertTrue(all(row["state"] == "complete" for row in self.storage.state["requests"].values()))

    def test_independent_managers_racing_cas_issue_only_one_remaining_permit(self):
        for post_id in range(1, 40):
            self.spend(post_id)
        self.storage.load_barrier = threading.Barrier(2)
        first = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)
        second = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)
        def attempt(budget, post_id):
            try:
                return self.reserve(post_id, budget=budget)
            except bridge.OpenAIBridgeBudgetUnavailable:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt, first, 40), pool.submit(attempt, second, 41)]
            handles = [future.result(timeout=5) for future in futures]
        self.storage.load_barrier = None
        self.assertEqual(sum(handle is not None for handle in handles), 1)
        self.assertEqual(len(self.storage.state["requests"]), 40)
        self.assertEqual(sum(Decimal(r["reserved_usd"]) for r in self.storage.state["requests"].values()), Decimal("10"))

    def test_abandon_does_not_wait_for_in_flight_completion_write(self):
        handle = self.reserve()
        self.budget.authorize_send(handle)
        self.storage.save_entered, self.storage.save_release = threading.Event(), threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.budget.complete, handle, {"input_tokens": 10, "output_tokens": 5})
            self.assertTrue(self.storage.save_entered.wait(timeout=2))
            start = time.monotonic()
            self.budget.abandon(handle)
            self.assertLess(time.monotonic() - start, 0.5)
            self.storage.save_release.set()
            with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
                future.result(timeout=3)
        # A conclusive provider receipt can have persisted, but cancellation
        # still denies publication/further calls in this process, without refund.
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.assert_publishable(10)
        self.assertEqual(self.storage.state["requests"][handle.request_id]["reserved_usd"], "0.25")

    def test_expiry_checked_at_reservation_and_again_immediately_before_send(self):
        self.now = bridge.ENDS_AT - timedelta(seconds=1)
        handle = self.reserve()
        self.now = bridge.ENDS_AT
        with self.assertRaises(bridge.OpenAIBridgeExpired):
            self.budget.authorize_send(handle)
        with self.assertRaises(bridge.OpenAIBridgeExpired):
            self.reserve(11)
        with self.assertRaises(bridge.OpenAIBridgeExpired):
            self.budget.assert_publishable(10)
        self.assertEqual(self.storage.state["requests"][handle.request_id]["state"], "reserved")

    def test_slow_reservation_checkpoint_cannot_return_expired_permit(self):
        save = self.storage.save
        def after_expiry(state, sha):
            save(state, sha)
            self.now = bridge.ENDS_AT
        self.storage.save = after_expiry
        with self.assertRaises(bridge.OpenAIBridgeExpired):
            self.reserve()
        self.assertEqual(len(self.storage.state["requests"]), 1)
        self.assertEqual(self.budget._issued, {})

    def test_received_usage_can_be_recorded_after_expiry_without_authorizing_publication(self):
        self.now = bridge.ENDS_AT - timedelta(seconds=1)
        handle = self.reserve()
        self.budget.authorize_send(handle)
        self.now = bridge.ENDS_AT + timedelta(seconds=1)
        self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        self.assertEqual(self.storage.state["requests"][handle.request_id]["state"], "complete")
        with self.assertRaises(bridge.OpenAIBridgeExpired):
            self.budget.assert_publishable(10)

    def test_future_or_rolled_back_clock_fails_closed(self):
        self.spend()
        self.now -= timedelta(seconds=1)
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.budget.preflight()
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.reserve(11)
        for moment in (datetime(2026, 12, 14), bridge.STARTS_AT - timedelta(seconds=1)):
            with self.subTest(moment=moment):
                other = bridge.OpenAIBridgeBudget(MemoryStorage(), clock=lambda: moment)
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    other.preflight()

    def test_wrong_campaign_price_or_receipt_never_resets_to_zero(self):
        handle = self.spend()
        original = copy.deepcopy(self.storage.state)
        mutations = [
            lambda s: s.update(bridge_id="new-month-new-allowance"),
            lambda s: s.update(ceiling_usd="100.00"),
            lambda s: s.update(schema_version=True),
            lambda s: s.update(expires_at="2027-02-01T00:00:00Z"),
            lambda s: s["requests"][handle.request_id].update(reserved_usd="0.00006"),
            lambda s: s["requests"][handle.request_id].update(state="refunded"),
            lambda s: s["requests"][handle.request_id].update(usage={"input_tokens": 10, "output_tokens": 5, "uncached_estimate_usd": "0"}),
            lambda s: s["requests"][handle.request_id].update(reserved_at="2026-12-15T00:00:00Z"),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                self.storage.state = copy.deepcopy(original)
                mutate(self.storage.state)
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.budget.preflight()
                self.assertEqual(self.storage.save_calls, 2)

    def test_invalid_request_arguments_and_failed_reads_never_reserve(self):
        bad = [
            (True, DIGEST, "gpt-4.1", 1_024, 8_192),
            (10, "bad", "gpt-4.1", 1_024, 8_192),
            (10, DIGEST, "openrouter/openai/gpt-4.1", 1_024, 8_192),
            (10, DIGEST, "gpt-5.6-sol", 1_024, 8_192),
            (10, DIGEST, "gpt-4.1", True, 8_192),
            (10, DIGEST, "gpt-4.1", 0, 8_192),
            (10, DIGEST, "gpt-4.1", 101_025, 8_192),
            (10, DIGEST, "gpt-4.1", 1_024, 8_193),
            (10, DIGEST, "gpt-4o-mini", 1_024, 16_385),
        ]
        for args in bad:
            with self.subTest(args=args):
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.budget.reserve(*args)
        self.storage.fail_read = True
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable) as caught:
            self.reserve()
        self.assertNotIn("fake-provider-key", str(caught.exception))
        self.assertEqual(self.storage.save_calls, 0)


class BridgeStorageTests(GitHubTestCase):
    def setUp(self):
        super().setUp()
        self.storage = bridge.GitHubBridgeStorage(self.runner())

    def budget(self):
        return bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)

    def test_constructor_and_load_never_initialize_any_state(self):
        self.assertEqual(self.server.calls, [])
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.storage.load()
        self.assertEqual(set(self.server.files), {PATH})
        self.assertTrue(all(method == "GET" for method, _ in self.server.calls))

    def test_explicit_initialization_preserves_all_existing_journal_metadata(self):
        manifest = {"version": 1, "resources": ["old-receipt"],
                    "legacy_cutover": {"mode": "legacy-frozen-no-retries"},
                    "fixed_search_budget_v1": {"version": 1, "path": "existing-search.enc"}}
        self.server.files[PATH] = self.codec.encode(json.dumps(manifest).encode())
        self.storage.initialize_once()
        after = json.loads(self.codec.decode(self.server.files[PATH]))
        self.assertEqual({key: value for key, value in after.items() if key != bridge.MARKER}, manifest)
        self.assertEqual(after[bridge.MARKER]["bridge_id"], bridge.BRIDGE_ID)
        state, _ = self.storage.load()
        self.assertEqual(state["requests"], {})
        self.assertEqual(set(self.server.files), {PATH, self.storage.contents.path})
        self.assertNotIn(b"ceiling_usd", self.server.files[self.storage.contents.path])

    def test_initialization_is_idempotent_and_does_not_refund_existing_request(self):
        self.storage.initialize_once()
        budget = self.budget()
        handle = budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        before = copy.deepcopy(self.server.files)
        start = len(self.server.calls)
        self.storage.initialize_once()
        self.assertEqual(self.server.files, before)
        self.assertTrue(all(method == "GET" for method, _ in self.server.calls[start:]))
        state, _ = self.storage.load()
        self.assertEqual(state["requests"][handle.request_id]["state"], "reserved")

    def test_missing_root_journal_is_never_initialized(self):
        del self.server.files[PATH]
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.storage.initialize_once()
        self.assertEqual(self.server.files, {})
        self.assertTrue(all(method == "GET" for method, _ in self.server.calls))

    def test_missing_registered_sidecar_never_recreated(self):
        self.storage.initialize_once()
        del self.server.files[self.storage.contents.path]
        start = len(self.server.calls)
        for action in (self.storage.load, self.storage.initialize_once):
            with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                action()
        self.assertNotIn(self.storage.contents.path, self.server.files)
        self.assertTrue(all(method == "GET" for method, _ in self.server.calls[start:]))

    def test_valid_unregistered_sidecar_is_registered_without_overwriting_spending(self):
        memory = MemoryStorage()
        budget = bridge.OpenAIBridgeBudget(memory, clock=lambda: NOW)
        handle = budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        sealed = self.codec.encode(json.dumps(memory.state).encode(), bridge.RESOURCE)
        self.server.files[self.storage.contents.path] = sealed
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.storage.load()
        self.storage.initialize_once()
        self.assertEqual(self.server.files[self.storage.contents.path], sealed)
        self.assertEqual(self.storage.load()[0]["requests"][handle.request_id]["reserved_usd"], "0.25")

    def test_corrupt_or_other_campaign_sidecar_is_never_replaced(self):
        for content in (
            b"corrupt ciphertext",
            self.codec.encode(json.dumps(bridge._empty_state()).encode(), "ended-sol-campaign"),
            self.codec.encode(json.dumps({**bridge._empty_state(), "bridge_id": "new-allowance"}).encode(), bridge.RESOURCE),
        ):
            with self.subTest(content=content[:12]):
                self.server.files[self.storage.contents.path] = content
                start = len(self.server.calls)
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.storage.initialize_once()
                self.assertEqual(self.server.files[self.storage.contents.path], content)
                self.assertTrue(all(method == "GET" for method, _ in self.server.calls[start:]))

    def test_wrong_manifest_marker_cannot_silently_create_another_budget(self):
        self.storage.initialize_once()
        original = json.loads(self.codec.decode(self.server.files[PATH]))
        for key, value in (("ceiling_usd", "100.00"), ("path", "different.enc"), ("schema_version", True)):
            manifest = copy.deepcopy(original)
            manifest[bridge.MARKER][key] = value
            self.server.files[PATH] = self.codec.encode(json.dumps(manifest).encode())
            start = len(self.server.calls)
            with self.subTest(key=key):
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.storage.initialize_once()
                self.assertTrue(all(method == "GET" for method, _ in self.server.calls[start:]))

    def test_interrupted_sidecar_creation_needs_registration_and_preserves_existing_file(self):
        self.server.lose_ack = "after"
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.storage.initialize_once()
        sealed = self.server.files[self.storage.contents.path]
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.storage.load()
        self.storage.initialize_once()
        self.assertEqual(self.server.files[self.storage.contents.path], sealed)

    def test_lost_manifest_ack_fails_activation_without_losing_valid_state(self):
        self.server.lose_root_ack = "after"
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.storage.initialize_once()
        before = copy.deepcopy(self.server.files)
        self.storage.initialize_once()
        self.assertEqual(self.server.files, before)

    def test_lost_real_cas_ack_after_reservation_quarantines_post_after_restart(self):
        self.storage.initialize_once()
        self.server.lose_ack = "after"
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.budget().reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        restarted = self.budget()
        self.assertEqual(restarted.preflight()["blocked_post_ids"], [10])
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            restarted.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)

    def test_stale_sidecar_get_cannot_overwrite_a_newer_reservation(self):
        self.storage.initialize_once()
        stale = self.server.files[self.storage.contents.path]
        self.budget().reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        current = self.server.files[self.storage.contents.path]
        self.server.stale_reads.append(stale)
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            self.budget().reserve(11, DIGEST, "gpt-4.1", 92_232, 8_192)
        self.assertEqual(self.server.files[self.storage.contents.path], current)
        self.assertEqual(len(self.storage.load()[0]["requests"]), 1)


if __name__ == "__main__":
    unittest.main()
