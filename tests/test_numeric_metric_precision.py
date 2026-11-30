"""Synthetic prompt/parser wiring; these fixtures do not measure LLM accuracy."""

import json
from unittest.mock import patch

from .support import OfflineTestCase, app, question


class NumericMetricPrecisionTests(OfflineTestCase):
    async def run_numeric_fixture(self, q, research, values):
        quantiles = [{"percentile": p, "value": value} for p, value in
                     zip((.1, .2, .4, .6, .8, .9), values)]
        reasoning = "\n".join(
            f"Percentile {int(row['percentile'] * 100)}: {row['value']}"
            for row in quantiles)
        calls = []

        async def invoke(model, prompt, *args, **kwargs):
            calls.append(str(prompt))
            return json.dumps(quantiles) if "You are a data analyst" in str(prompt) else reasoning

        bot = self.bot()
        with patch.object(app.GeneralLlm, "invoke", invoke):
            result = await bot._run_forecast_on_numeric(q, research)
        self.assertEqual(len(calls), 3)  # One forecaster and the existing two parser validation samples.
        self.assertEqual(result.reasoning, reasoning)
        self.assertEqual([p.value for p in result.prediction_value.declared_percentiles], values)
        for supplied in (q.resolution_criteria, q.fine_print, q.unit_of_measure, research):
            self.assertIn(supplied, calls[0])
        self.assertIn("do not impose the same grid on a published aggregate, average, rate, or index", calls[0])
        self.assertIn("Check any claimed step size against the supplied observations", calls[0])
        self.assertIn("respect genuine integer or quantization constraints established for that metric", calls[0])
        self.assertIn("Reporting precision alone does not determine predictive uncertainty", calls[0])
        for parser_prompt in calls[1:]:
            self.assertIn(reasoning, parser_prompt)
            self.assertIn(q.unit_of_measure, parser_prompt)
        self.assertFalse(bot.metaculus_client.forecasts)
        self.assertFalse(bot.metaculus_client.comments)

    async def test_weighted_average_keeps_non_tick_values_through_numeric_pipeline(self):
        q = question("gpr").model_copy(update={
            "question_text": "What will the published weighted mean basket price be?",
            "resolution_criteria": "Resolve to the future published weighted mean, in credits per basket.",
            "fine_print": "The published average is rounded to one credit, not to shop price ticks.",
            "unit_of_measure": "credits per basket",
            "lower_bound": 5000.0, "upper_bound": 10000.0,
            "open_lower_bound": False, "open_upper_bound": False,
        })
        research = ("Synthetic source: shops quote 7200 and 7250 credits in 50-credit ticks. "
                    "With weights 14% and 86%, the current published weighted mean is 7243 credits. "
                    "The future value is unknown.")
        await self.run_numeric_fixture(q, research, [7043, 7143, 7207, 7243, 7391, 7549])

    async def test_true_quantized_metric_keeps_binding_rules_and_values(self):
        q = question("percentage").model_copy(update={
            "question_text": "How many units will be delivered in complete five-unit packs?",
            "resolution_criteria": "Count units in complete delivered packs; each pack contains exactly five units.",
            "fine_print": "Partial packs do not count. The result is an integer multiple of five, between 0 and 100.",
            "unit_of_measure": "units",
        })
        await self.run_numeric_fixture(
            q, "Synthetic source: only complete five-unit packs qualify; the future count is unknown.",
            [5, 15, 30, 50, 70, 90])
