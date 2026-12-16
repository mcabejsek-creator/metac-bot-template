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
from unittest.mock import patch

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

    def settle_max(self, post_id, *, input_tokens=92_232):
        handle = self.reserve(post_id, input_tokens=input_tokens)
        self.budget.authorize_send(handle)
        self.budget.complete(handle, {"input_tokens": input_tokens, "output_tokens": 8_192})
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

    def test_complete_preserves_bound_and_settles_once_across_restart_and_new_month(self):
        self.now = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
        handle = self.spend()
        row = self.storage.state["requests"][handle.request_id]
        self.assertEqual(row["reserved_usd"], "0.25")
        self.assertEqual(row["usage"]["uncached_estimate_usd"], "0.00006")
        self.now += timedelta(minutes=2)
        restarted = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: self.now)
        status = restarted.preflight(10)
        self.assertEqual(Decimal(status["reserved_usd"]), Decimal("0.25"))
        self.assertEqual(Decimal(status["accounted_usd"]), Decimal("0.000072"))
        self.assertEqual(Decimal(status["remaining_usd"]), Decimal("9.999928"))
        self.assertEqual(Decimal(status["completed_margin_usd"]), Decimal("0.000012"))
        self.assertEqual(status["remaining_usd"], status["admission_room_usd"])
        self.assertEqual(status["blocked_post_ids"], [])
        restarted.assert_publishable(10)

    def test_same_prompt_still_gets_independent_paid_sample_reservations(self):
        first = self.spend()
        second = self.spend()
        self.assertNotEqual(first.request_id, second.request_id)
        self.assertEqual(first.request_digest, second.request_digest)
        self.assertEqual(Decimal(self.budget.preflight()["reserved_usd"]), Decimal("0.50"))
        self.assertEqual(Decimal(self.budget.preflight()["accounted_usd"]), Decimal("0.000144"))

    def test_original_rows_survive_gross_bounds_exceeding_ten_without_reinitialization(self):
        for post_id in range(1, 41):
            self.spend(post_id)
        original = copy.deepcopy(self.storage.state)
        restarted = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)
        status = restarted.preflight()
        self.assertEqual(Decimal(status["reserved_usd"]), Decimal("10"))
        self.assertEqual(Decimal(status["remaining_usd"]), Decimal("9.99712"))
        self.assertEqual(self.storage.state, original)
        self.assertEqual(self.storage.save_calls, 80)
        self.spend(41, budget=restarted)
        again = restarted.preflight()
        self.assertEqual(Decimal(again["reserved_usd"]), Decimal("10.25"))
        self.assertEqual(Decimal(again["accounted_usd"]), Decimal("0.002952"))
        for key, row in original["requests"].items():
            self.assertEqual(self.storage.state["requests"][key], row)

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
        status = restarted.preflight()
        self.assertEqual(Decimal(status["reserved_usd"]), Decimal("0.50"))
        self.assertEqual(Decimal(status["unfinished_reserved_usd"]), Decimal("0.50"))
        self.assertEqual(Decimal(status["accounted_usd"]), Decimal("0.50"))
        self.assertEqual(Decimal(status["remaining_usd"]), Decimal("9.50"))
        self.assertEqual(Decimal(status["admission_room_usd"]), Decimal("9.40"))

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

    def test_lost_completion_ack_blocks_current_post_even_with_a_persisted_receipt(self):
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
        status = self.budget.preflight()
        self.assertEqual(Decimal(status["reserved_usd"]), Decimal("0.25"))
        self.assertEqual(Decimal(status["accounted_usd"]), Decimal("0.000072"))
        self.assertEqual(status["blocked_post_ids"], [10])
        for change in ("missing", "different"):
            altered = copy.deepcopy(self.storage.state)
            if change == "missing":
                del altered["requests"][handle.request_id]
            else:
                altered["requests"][handle.request_id]["request_digest"] = "b" * 64
            with self.subTest(change=change), patch.object(self.storage, "state", altered), \
                    self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                self.budget.preflight()
        restarted = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)
        self.assertEqual(Decimal(restarted.preflight()["accounted_usd"]), Decimal("0.000072"))

    def test_lost_completion_without_durable_receipt_keeps_entire_hold(self):
        handle = self.reserve()
        self.budget.authorize_send(handle)
        self.storage.lose_ack = "before"
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        restarted = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)
        self.assertEqual(Decimal(restarted.preflight()["accounted_usd"]), Decimal("0.25"))
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.reserve(budget=restarted)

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
            {"input_tokens": 0, "output_tokens": 5},
            {"input_tokens": 10, "output_tokens": 0},
            {"input_tokens": 10, "output_tokens": float("nan")},
        ):
            with self.subTest(usage=usage):
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    self.budget.complete(handle, usage)
        self.assertEqual(self.storage.state["requests"][handle.request_id]["state"], "reserved")
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            self.budget.assert_publishable(10)

    def test_fixed_cap_refuses_next_post_and_completed_last_forecast_can_publish(self):
        for post_id in range(1, 34):
            self.settle_max(post_id)
        # 33 * 0.30 + 0.083334 * 1.20 = 10.0000008. One token less fits.
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.reserve(34, input_tokens=8_899)
        self.settle_max(34, input_tokens=8_898)
        amounts, _ = bridge._validate_state(self.storage.state)
        self.assertEqual(amounts.accounted, Decimal("9.9999984"))
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.reserve(35)
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.budget.preflight()
        self.budget.assert_publishable(34)
        self.assertEqual(len(self.storage.state["requests"]), 34)

    def test_pending_call_near_cap_protects_its_possible_margin_until_settlement(self):
        for post_id in range(1, 33):
            self.settle_max(post_id)
        handle = self.reserve(33)
        self.budget.authorize_send(handle)
        other = bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)
        status = other.preflight(34)
        self.assertEqual(Decimal(status["unfinished_reserved_usd"]), Decimal("0.25"))
        self.assertEqual(Decimal(status["remaining_usd"]), Decimal("0.15"))
        self.assertEqual(Decimal(status["admission_room_usd"]), Decimal("0.10"))
        # A $0.10 request needs $0.12. The outstanding call could still
        # consume its full $0.25 plus $0.05 in margin.
        revision = self.storage.revision
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.reserve(34, budget=other, input_tokens=17_232)
        self.assertEqual(self.storage.revision, revision)
        self.budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        self.spend(34, budget=other, input_tokens=17_232)
        self.assertEqual(Decimal(other.preflight()["accounted_usd"]), Decimal("9.600144"))

    def test_start_preflight_stops_before_search_when_primary_request_cannot_fit(self):
        for post_id in range(1, 34):
            self.settle_max(post_id)
        self.budget.reserve(40, DIGEST, "gpt-4o-mini", 101_024, 16_384)
        with self.assertRaises(bridge.OpenAIBridgeBudgetExhausted):
            self.budget.preflight(41)
        self.budget.assert_publishable(33)
        self.assertEqual(bridge.MIN_PRIMARY_REQUEST_RESERVE_USD, Decimal("0.067584"))
        self.assertEqual(bridge.MIN_PRIMARY_WITH_MARGIN_USD, Decimal("0.0811008"))

    def test_shared_manager_concurrency_cannot_overspend(self):
        def attempt(post_id):
            try:
                self.settle_max(post_id)
                return "complete"
            except bridge.OpenAIBridgeBudgetExhausted:
                return "exhausted"
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(1, 46)))
        self.assertEqual(results.count("complete"), 33)
        self.assertEqual(results.count("exhausted"), 12)
        self.assertEqual(len(self.storage.state["requests"]), 33)
        self.assertEqual(bridge._validate_state(self.storage.state)[0].accounted, Decimal("9.90"))
        self.assertTrue(all(row["state"] == "complete" for row in self.storage.state["requests"].values()))

    def test_independent_managers_racing_cas_issue_only_one_remaining_permit(self):
        for post_id in range(1, 33):
            self.settle_max(post_id)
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
        self.assertEqual(len(self.storage.state["requests"]), 33)
        amounts, _ = bridge._validate_state(self.storage.state)
        self.assertEqual(amounts.accounted, Decimal("9.85"))
        self.assertEqual(amounts.admission_room, Decimal("0.10"))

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
        # still denies publication/further calls in this process.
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
        # Simulated replica reads advance through the supplied responses immediately.
        delay = patch("time.sleep")
        delay.start()
        self.addCleanup(delay.stop)

    def budget(self):
        return bridge.OpenAIBridgeBudget(self.storage, clock=lambda: NOW)

    def complete_and_capture_prior_blob(self, budget, post_id=10):
        handle = budget.reserve(post_id, DIGEST, "gpt-4.1", 92_232, 8_192)
        prior = self.server.files[self.storage.contents.path]
        budget.authorize_send(handle)
        budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        return handle, prior

    def sidecar_calls_since(self, start):
        return [method for method, url in self.server.calls[start:]
                if url == self.storage.contents.url]

    def test_exact_pre_completion_blob_then_current_allows_new_reservation_once(self):
        self.storage.initialize_once()
        budget = self.budget()
        first, prior = self.complete_and_capture_prior_blob(budget)
        self.server.stale_reads.append(prior)
        start = len(self.server.calls)
        second = budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        self.assertEqual(self.sidecar_calls_since(start), ["GET", "GET", "PUT"])
        self.assertNotEqual(second.request_id, first.request_id)
        with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
            budget.authorize_send(first)
        budget.authorize_send(second)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.authorize_send(second)
        state, _ = self.storage.load()
        self.assertEqual(state["requests"][first.request_id]["state"], "complete")
        self.assertEqual(state["requests"][second.request_id]["state"], "reserved")
        self.assertEqual(bridge._validate_state(state)[0].accounted, Decimal("0.250072"))

    def test_prepublication_read_requires_fresh_receipt_without_any_new_write(self):
        self.storage.initialize_once()
        budget = self.budget()
        _, prior = self.complete_and_capture_prior_blob(budget)
        committed = self.server.files[self.storage.contents.path]
        self.server.stale_reads.append(prior)
        start = len(self.server.calls)
        budget.assert_publishable(10)
        self.assertEqual(self.sidecar_calls_since(start), ["GET", "GET"])
        self.assertEqual(self.server.files[self.storage.contents.path], committed)

    def test_second_stale_read_or_unknown_blob_identity_never_grants_new_permit(self):
        self.storage.initialize_once()
        budget = self.budget()
        _, prior = self.complete_and_capture_prior_blob(budget)
        # Equal decrypted content under different ciphertext is a different Git blob.
        other_sha = self.codec.encode(self.codec.decode(prior, bridge.RESOURCE), bridge.RESOURCE)
        self.assertNotEqual(prior, other_sha)
        for responses in ([other_sha], [prior, prior]):
            with self.subTest(reads=len(responses)):
                self.server.stale_reads.extend(responses)
                start = len(self.server.calls)
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
                self.assertEqual(self.sidecar_calls_since(start), ["GET"] * len(responses))

    def test_foreign_pending_on_fresh_read_remains_fully_reserved_and_blocks_publication(self):
        self.storage.initialize_once()
        budget = self.budget()
        _, prior = self.complete_and_capture_prior_blob(budget)
        self.budget().reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        self.server.stale_reads.append(prior)
        start = len(self.server.calls)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.assert_publishable(10)
        self.assertEqual(self.sidecar_calls_since(start), ["GET", "GET"])
        start = len(self.server.calls)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        self.assertEqual(self.sidecar_calls_since(start), ["GET"])
        self.assertEqual(Decimal(self.budget().preflight()["unfinished_reserved_usd"]), Decimal("0.25"))

    def test_new_view_must_preserve_every_acknowledged_terminal_row(self):
        self.storage.initialize_once()
        budget = self.budget()
        earlier, _ = self.complete_and_capture_prior_blob(budget, 11)
        _, prior = self.complete_and_capture_prior_blob(budget, 10)
        committed, _ = self.storage.load()
        for change in ("missing", "different"):
            with self.subTest(change=change):
                current = copy.deepcopy(committed)
                if change == "missing":
                    del current["requests"][earlier.request_id]
                else:
                    # Still a schema-valid terminal receipt, but a different request.
                    current["requests"][earlier.request_id]["request_digest"] = "b" * 64
                conflicting = self.codec.encode(json.dumps(current).encode(), bridge.RESOURCE)
                self.server.stale_reads.extend([prior, conflicting])
                start = len(self.server.calls)
                with self.assertRaises(bridge.OpenAIBridgeBudgetUnavailable):
                    budget.assert_publishable(10)
                self.assertEqual(self.sidecar_calls_since(start), ["GET", "GET"])

    def test_lost_completion_ack_quarantines_only_its_post_with_exact_remote_settlement(self):
        self.storage.initialize_once()
        budget = self.budget()
        first = budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        budget.authorize_send(first)
        self.server.lose_ack = "after"
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.complete(first, {"input_tokens": 10, "output_tokens": 5})

        state, _ = self.storage.load()
        for defect in ("missing", "different"):
            conflicted = copy.deepcopy(state)
            if defect == "missing":
                del conflicted["requests"][first.request_id]
            else:
                conflicted["requests"][first.request_id]["request_digest"] = "b" * 64
            self.server.stale_reads.append(self.codec.encode(json.dumps(conflicted).encode(), bridge.RESOURCE))
            start = len(self.server.calls)
            with self.subTest(defect=defect), self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
                budget.reserve(11, DIGEST, "gpt-4.1", 92_232, 8_192)
            self.assertEqual(self.sidecar_calls_since(start), ["GET"])

        other = budget.reserve(11, DIGEST, "gpt-4.1", 92_232, 8_192)
        budget.authorize_send(other)
        budget.complete(other, {"input_tokens": 10, "output_tokens": 5})
        budget.assert_publishable(11)
        summary = budget.preflight()
        self.assertEqual(summary["blocked_post_ids"], [10])
        self.assertEqual(Decimal(summary["accounted_usd"]), Decimal("0.000144"))
        start = len(self.server.calls)
        for action in (lambda: budget.preflight(10), lambda: budget.assert_publishable(10),
                       lambda: budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192),
                       lambda: budget.authorize_send(first),
                       lambda: budget.complete(first, {"input_tokens": 10, "output_tokens": 5})):
            with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
                action()
        self.assertEqual(self.server.calls[start:], [])

    def test_lost_terminal_ack_stays_blocked_even_if_remote_blob_is_complete(self):
        self.storage.initialize_once()
        budget = self.budget()
        handle = budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        budget.authorize_send(handle)
        self.server.lose_ack = "after"
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.complete(handle, {"input_tokens": 10, "output_tokens": 5})
        start = len(self.server.calls)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.assert_publishable(10)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        self.assertEqual(self.server.calls[start:], [])
        self.assertEqual(self.storage.load()[0]["requests"][handle.request_id]["state"], "complete")

    def test_completion_cannot_be_retried_after_observed_reservation_disappears(self):
        self.storage.initialize_once()
        missing = self.server.files[self.storage.contents.path]
        budget = self.budget()
        handle = budget.reserve(10, DIGEST, "gpt-4.1", 92_232, 8_192)
        budget.authorize_send(handle)
        self.server.stale_reads.append(missing)
        usage = {"input_tokens": 10, "output_tokens": 5}
        start = len(self.server.calls)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.complete(handle, usage)
        self.assertEqual(self.sidecar_calls_since(start), ["GET"])
        # The next GET would return the actual reservation. Directly invoking
        # complete again still cannot settle this ambiguous checkpoint.
        start = len(self.server.calls)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.complete(handle, usage)
        with self.assertRaises(bridge.OpenAIBridgeRequestUncertain):
            budget.assert_publishable(10)
        self.assertEqual(self.server.calls[start:], [])
        status = self.budget().preflight()
        self.assertEqual(status["blocked_post_ids"], [10])
        self.assertEqual(Decimal(status["unfinished_reserved_usd"]), Decimal("0.25"))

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
