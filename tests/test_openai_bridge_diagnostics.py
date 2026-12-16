"""Safe failure phases without changing bridge reservations or retry policy."""

import json
from decimal import Decimal
import traceback

import httpx

from .support import OfflineTestCase, question
from .test_openai_bridge_budget import MemoryStorage
from .test_openai_bridge_model import KEY, NOW, ORGANIZATION, PROJECT, completion
from forecasting_tools.ai_models.resource_managers.monetary_cost_manager import MonetaryCostManager
from openai_bridge_budget import (
    ENDS_AT, OpenAIBridgeBudget, OpenAIBridgeBudgetExhausted,
    OpenAIBridgeExpired, OpenAIBridgeRequestUncertain,
)
from openai_bridge_model import OpenAiBridgeClient, OpenAiBridgeModel, OpenAiBridgeModelError


PRIVATE = "PRIVATE_DIAGNOSTIC_MARKER " + KEY + " " + ORGANIZATION + " " + PROJECT


class UnprintableProviderError(Exception):
    def __str__(self):
        raise AssertionError("Diagnostics evaluated private exception text")

    def __repr__(self):
        raise AssertionError("Diagnostics evaluated private exception repr")


class OpenAIBridgeDiagnosticTests(OfflineTestCase):
    def client(self):
        storage = MemoryStorage()
        budget = OpenAIBridgeBudget(storage, clock=lambda: NOW)
        calls = []

        async def transport(raw, headers):
            request = json.loads(raw)
            calls.append(request)
            return completion(model=request["model"])

        client = OpenAiBridgeClient(budget, KEY, ORGANIZATION, PROJECT, transport=transport)
        client.activate_post(47074)
        return client, storage, calls, transport

    def assert_diagnostic(self, error, phase, category):
        self.assertEqual(str(error),
                         "openai_bridge_request_failed_no_retry "
                         f"phase={phase} category={category}")
        self.assertIsNone(error.__cause__)
        self.assertTrue(error.__suppress_context__)
        exposed = "".join(traceback.format_exception(error))
        for value in (PRIVATE, KEY, ORGANIZATION, PROJECT):
            self.assertNotIn(value, exposed)

    async def assert_latched_without_replay(self, client, calls, expected_calls):
        for role in ("default", "parser", "summarizer"):
            with self.assertRaises(OpenAiBridgeModelError):
                await OpenAiBridgeModel(client, role).invoke("Do not repeat a failed request")
        with self.assertRaises(OpenAiBridgeModelError):
            client.assert_publishable(47074)
        self.assertEqual(len(calls), expected_calls)

    async def test_reservation_ack_loss_is_identified_without_dispatch_or_reset(self):
        for fault in ("before", "after"):
            with self.subTest(fault=fault):
                client, storage, calls, _ = self.client()
                storage.lose_ack = fault
                with self.assertRaises(OpenAiBridgeModelError) as caught:
                    await OpenAiBridgeModel(client).invoke(PRIVATE)
                self.assert_diagnostic(caught.exception, "reserve", "ledger_unavailable")
                await self.assert_latched_without_replay(client, calls, 0)
                self.assertIsNone(client.known_pause_error)
                rows = list(storage.state["requests"].values())
                self.assertEqual(len(rows), 1 if fault == "after" else 0)
                self.assertTrue(all(row["state"] == "reserved" for row in rows))
                restarted = OpenAIBridgeBudget(storage, clock=lambda: NOW)
                self.assertEqual(restarted.preflight()["blocked_post_ids"],
                                 [47074] if fault == "after" else [])

    async def test_completion_ack_loss_keeps_original_reservation_and_never_resends(self):
        for fault in ("before", "after"):
            with self.subTest(fault=fault):
                client, storage, calls, normal = self.client()
                reserved = []

                async def transport(raw, headers):
                    reserved.append(next(iter(storage.state["requests"].values()))["reserved_usd"])
                    result = await normal(raw, headers)
                    storage.lose_ack = fault
                    return result

                client._transport = transport
                with self.assertRaises(OpenAiBridgeModelError) as caught:
                    await OpenAiBridgeModel(client).invoke(PRIVATE)
                self.assert_diagnostic(caught.exception, "complete", "ledger_uncertain")
                await self.assert_latched_without_replay(client, calls, 1)
                self.assertIsNone(client.known_pause_error)
                rows = list(storage.state["requests"].values())
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["state"], "complete" if fault == "after" else "reserved")
                self.assertEqual(rows[0]["reserved_usd"], reserved[0])
                self.assertGreater(Decimal(reserved[0]), 0)

    async def test_transport_categories_never_expose_exception_text_or_retry_paid_post(self):
        variants = (
            (httpx.ReadTimeout(PRIVATE), "transport_timeout"),
            (httpx.ConnectError(PRIVATE), "transport_error"),
            (TimeoutError(PRIVATE), "deadline_exceeded"),
            (UnprintableProviderError(PRIVATE), "unexpected_error"),
        )
        for failure, category in variants:
            with self.subTest(category=category):
                client, storage, calls, normal = self.client()

                async def transport(raw, headers):
                    await normal(raw, headers)
                    raise failure

                client._transport = transport
                with self.assertRaises(OpenAiBridgeModelError) as caught:
                    await OpenAiBridgeModel(client).invoke(PRIVATE)
                self.assert_diagnostic(caught.exception, "transport", category)
                await self.assert_latched_without_replay(client, calls, 1)
                rows = list(storage.state["requests"].values())
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["state"], "reserved")
                restarted = OpenAIBridgeBudget(storage, clock=lambda: NOW)
                with self.assertRaises(OpenAIBridgeRequestUncertain):
                    restarted.preflight(47074)

    async def test_real_sdk_limit_is_identified_before_any_reservation(self):
        client, storage, calls, _ = self.client()
        with MonetaryCostManager(.01):
            MonetaryCostManager.increase_current_usage_in_parent_managers(.02)
            with self.assertRaises(OpenAiBridgeModelError) as caught:
                await OpenAiBridgeModel(client).invoke(PRIVATE)
        self.assert_diagnostic(caught.exception, "cost_preflight", "sdk_cost_limit")
        self.assertEqual(storage.state["requests"], {})
        self.assertIsNone(client.known_pause_error)
        await self.assert_latched_without_replay(client, calls, 0)

    async def test_cap_and_expiry_remain_known_funding_pauses(self):
        for expiry in (False, True):
            with self.subTest(expiry=expiry):
                client, storage, calls, _ = self.client()
                if expiry:
                    client.budget.clock = lambda: ENDS_AT
                    expected = OpenAIBridgeExpired
                    category = "authorization_expired"
                else:
                    # Exhaust the real lifetime allowance with acknowledged
                    # synthetic receipts, independently of the model transport.
                    for post_id in range(1, 35):
                        bound = 92_232 if post_id <= 33 else 8_898
                        handle = client.budget.reserve(post_id, "a" * 64, "gpt-4.1", bound, 8_192)
                        client.budget.authorize_send(handle)
                        client.budget.complete(handle, {"input_tokens": bound, "output_tokens": 8_192})
                    expected = OpenAIBridgeBudgetExhausted
                    category = "budget_exhausted"
                before = len(storage.state["requests"])
                with self.assertRaises(OpenAiBridgeModelError) as caught:
                    await OpenAiBridgeModel(client).invoke(PRIVATE)
                self.assert_diagnostic(caught.exception, "reserve", category)
                self.assertIsInstance(client.known_pause_error, expected)
                await self.assert_latched_without_replay(client, calls, 0)
                self.assertIsInstance(client.known_pause_error, expected)
                self.assertEqual(len(storage.state["requests"]), before)

    async def test_actual_sdk_pipeline_has_no_inherited_positive_cost_cap(self):
        self.accelerate_parser_retries()
        storage = MemoryStorage()
        budget = OpenAIBridgeBudget(storage, clock=lambda: NOW)
        limits = []

        async def transport(raw, headers):
            request = json.loads(raw)
            limits.append([manager.hard_limit for manager in MonetaryCostManager.get_active_cost_managers()])
            prompt = request["messages"][-1]["content"]
            if "You are a data analyst" in prompt:
                answer = '{"prediction_in_decimal": 0.65}'
            elif "Please summarize" in prompt:
                answer = "Synthetic research summary."
            else:
                answer = "Synthetic reasoning. Probability of YES: 65%."
            return completion(model=request["model"], answer=answer)

        client = OpenAiBridgeClient(budget, KEY, ORGANIZATION, PROJECT, transport=transport)
        q = question("japanese_diet")
        client.activate_post(q.id_of_post)
        bot = self.bot(research_reports_per_question=1, predictions_per_research_report=3,
                       enable_summarize_research=True)
        bot._openai_bridge = client
        for role in ("default", "parser", "summarizer"):
            bot._llms[role] = OpenAiBridgeModel(client, role)
        report = await bot.forecast_question(q)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.prediction, .65)
        self.assertEqual(len(limits), 10)  # 1 summary + 3 forecasts + 6 parser samples.
        self.assertEqual(limits, [[0]] * 10)  # SDK zero means no finite cost cap.
        self.assertTrue(all(row["state"] == "complete" for row in storage.state["requests"].values()))
