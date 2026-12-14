"""Real SDK parser failures must not become publishable bridge reports."""

import json
from decimal import Decimal
from unittest.mock import patch

from forecasting_tools import BinaryReport

from .support import LocalMetaculus, OfflineTestCase, question
from .test_openai_bridge_model import (
    KEY, NOW, ORGANIZATION, PROJECT, MemoryStorage, completion,
)
from forecast_validation import ForecastValidationError
from openai_bridge_budget import OpenAIBridgeBudget
from openai_bridge_model import OpenAiBridgeClient, OpenAiBridgeModel


VALID = '{"prediction_in_decimal": 0.65}'
FIRST_ESTIMATE = "SYNTHETIC_FIRST_ESTIMATE"


class OpenAIBridgePublicationTests(OfflineTestCase):
    def bridge_bot(self, first_parser_answers):
        """Use actual forecasting, formatting, reservations and publication capture.

        Only the paid transport is synthetic. The first estimate's parser is
        controlled independently of the second, so the real SDK can retain a
        surviving estimate after terminal validation failure in the first.
        """
        self.accelerate_parser_retries()
        storage = MemoryStorage()
        budget = OpenAIBridgeBudget(storage, clock=lambda: NOW)
        calls = []
        first_answers = iter(first_parser_answers)
        forecasts = 0

        async def transport(raw, headers):
            nonlocal forecasts
            request = json.loads(raw)
            prompt = request["messages"][-1]["content"]
            if request["model"] == "gpt-4.1":
                forecasts += 1
                target = "first" if forecasts == 1 else "second"
                marker = FIRST_ESTIMATE if target == "first" else "SYNTHETIC_SECOND_ESTIMATE"
                answer = marker + ". Probability of YES: 65%."
            else:
                self.assertIn("You are a data analyst", prompt)
                target = "first" if FIRST_ESTIMATE in prompt else "second"
                answer = next(first_answers, first_parser_answers[-1]) if target == "first" else VALID
            # The bridge must acknowledge a reservation before every fake POST,
            # even if the answer later fails application-level validation.
            row = list(storage.state["requests"].values())[-1]
            self.assertEqual(row["state"], "reserved")
            calls.append((request["model"], target, answer))
            return completion(model=request["model"], answer=answer)

        bridge = OpenAiBridgeClient(budget, KEY, ORGANIZATION, PROJECT, transport=transport)
        sink = LocalMetaculus()
        bot = self.bot(
            research_reports_per_question=1,
            predictions_per_research_report=2,
            publish_reports_to_metaculus=True,
            metaculus_client=sink,
        )
        bot._openai_bridge = bridge
        for role in ("default", "parser", "summarizer"):
            bot._llms[role] = OpenAiBridgeModel(bridge, role)
        q = question("japanese_diet")
        bridge.activate_post(q.id_of_post)
        return bot, q, sink, bridge, storage, calls

    def observe_sdk_reports(self):
        reports = []
        original = BinaryReport.publish_report_to_metaculus

        async def observe(report, metaculus_client=None):
            reports.append(report)
            return await original(report, metaculus_client=metaculus_client)

        self.start_patch(patch.object(BinaryReport, "publish_report_to_metaculus", observe))
        return reports

    def assert_all_posts_remain_charged(self, bridge, storage, calls, post_id):
        rows = list(storage.state["requests"].values())
        self.assertEqual(len(rows), len(calls))
        self.assertTrue(rows)
        self.assertTrue(all(row["state"] == "complete" for row in rows))
        reserved = sum(Decimal(row["reserved_usd"]) for row in rows)
        self.assertGreater(reserved, 0)
        self.assertEqual(Decimal(bridge.budget.preflight()["reserved_usd"]), reserved)
        # This is deliberately still permitted by the transport/budget guard.
        # The publication boundary must independently inspect generation errors.
        bridge.assert_publishable(post_id)
        self.assertIsNone(bridge.known_pause_error)

    async def test_exhausted_parser_validation_cannot_save_or_publish_surviving_estimate(self):
        bot, q, sink, bridge, storage, calls = self.bridge_bot(
            ['{"prediction_in_decimal": 2.0}'])
        captured = self.observe_sdk_reports()
        result = await bot.forecast_questions([q], return_exceptions=True)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].prediction, .65)
        self.assertTrue(any("ForecastValidationError" in error for error in captured[0].errors))
        self.assertEqual(sum(model == "gpt-4o-mini" and target == "first"
                             for model, target, _ in calls), 3)
        self.assertEqual(sum(model == "gpt-4o-mini" and target == "second"
                             for model, target, _ in calls), 2)
        self.assert_all_posts_remain_charged(bridge, storage, calls, q.id_of_post)

        self.assertIsInstance(result[0], RuntimeError)
        self.assertIsInstance(result[0].__cause__, ForecastValidationError)
        self.assertEqual((sink.forecasts, sink.comments), ([], []))
        self.assertEqual(self.publication_store.steps(bot._publication_key(q)), [])
        self.assertIsNone(self.publication_store.pending(bot._publication_resource(q)))

    async def test_recovered_formatter_retry_can_publish_and_restore_once(self):
        bot, q, sink, bridge, storage, calls = self.bridge_bot(["not valid JSON", VALID, VALID])
        captured = self.observe_sdk_reports()
        report = await bot.forecast_question(q)

        self.assertEqual(report.errors, [])
        self.assertEqual(report.prediction, .65)
        self.assertEqual(captured, [report])
        self.assertEqual(sum(model == "gpt-4o-mini" and target == "first"
                             for model, target, _ in calls), 3)
        self.assertEqual((len(sink.forecasts), len(sink.comments)), (1, 1))
        self.assert_all_posts_remain_charged(bridge, storage, calls, q.id_of_post)
        self.assertEqual([step["state"] for step in self.publication_store.steps(bot._publication_key(q))],
                         ["confirmed", "confirmed"])

        # Recovery uses the frozen clean report; neither formatter retries nor
        # forecasts/comments may be replayed after its confirmed publication.
        before = list(calls)
        restored = await bot.forecast_question(q)
        self.assertEqual(restored.errors, [])
        self.assertEqual(restored.prediction, report.prediction)
        self.assertEqual(calls, before)
        self.assertEqual((len(sink.forecasts), len(sink.comments)), (1, 1))
        self.assert_all_posts_remain_charged(bridge, storage, calls, q.id_of_post)
