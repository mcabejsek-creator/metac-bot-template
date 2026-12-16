"""Offline funding-route and publication-boundary regressions."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .support import LocalMetaculus, OfflineTestCase, app, question
from .test_automatic_one_selection import atomic, NOW
from automatic_one_selection import select_one_automatic_candidate
from openai_bridge_configuration import (
    APPROVAL, BRIDGE_SOURCE, MODEL_ID, MODEL_VERSION,
    OpenAIBridgeConfigurationError, configure_automatic_bridge,
    prepare_openai_bridge, record_openai_bridge_pause,
)
from openai_bridge_budget import (
    OpenAIBridgeBudgetExhausted, OpenAIBridgeExpired,
    OpenAIBridgeBudgetUnavailable,
)


class OpenAIBridgeConfigurationTests(OfflineTestCase):
    def approved_env(self):
        return {
            "VRCHCAB_AUTOMATIC_FUNDING_SOURCE": BRIDGE_SOURCE,
            "VRCHCAB_OPENAI_BRIDGE_APPROVAL": APPROVAL,
            "VRCHCAB_OPENAI_BRIDGE_KEY": "sk-proj-" + "offline-only-" * 8,
            "VRCHCAB_OPENAI_BRIDGE_ORG_ID": "org-offlinetest",
            "VRCHCAB_OPENAI_BRIDGE_PROJECT_ID": "proj_offlinetest",
            "METACULUS_PUBLICATION_BACKEND": "github",
        }

    def test_default_donation_does_not_consult_bridge_key_or_journal(self):
        bot = SimpleNamespace(_llms={"default": object()})
        original = dict(bot._llms)
        with patch("github_publication.configured_store", side_effect=AssertionError("No bridge I/O")):
            self.assertFalse(configure_automatic_bridge(bot, environ={
                "VRCHCAB_OPENAI_BRIDGE_KEY": "present-but-not-authorized",
                "OPENAI_API_KEY": "also-not-authorization",
            }))
        self.assertEqual(bot._llms, original)
        self.assertFalse(hasattr(bot, "_openai_bridge"))

    def test_unknown_mode_missing_approval_and_wrong_workflow_fail_before_storage(self):
        variants = [
            {"VRCHCAB_AUTOMATIC_FUNDING_SOURCE": "auto-fallback"},
            {"VRCHCAB_AUTOMATIC_FUNDING_SOURCE": BRIDGE_SOURCE},
            {**self.approved_env(), "METACULUS_PUBLICATION_BACKEND": "local"},
            {**self.approved_env(), "GITHUB_ACTIONS": "true", "GITHUB_RUN_ATTEMPT": "2"},
        ]
        with patch("github_publication.configured_store", side_effect=AssertionError("No journal I/O")):
            for env in variants:
                with self.subTest(env=env.get("GITHUB_RUN_ATTEMPT")), self.assertRaises(OpenAIBridgeConfigurationError):
                    configure_automatic_bridge(SimpleNamespace(_llms={}), environ=env)

    def test_all_three_roles_share_the_dedicated_guard_and_provenance(self):
        from openai_bridge_model import OpenAiBridgeModel
        env = self.approved_env()
        env.update({"GITHUB_REPOSITORY": "mcabejsek-creator/metac-bot-template",
                    "GITHUB_TOKEN": "offline-github-token", "METACULUS_TOKEN": "M" * 40})
        with patch.dict("os.environ", env, clear=True):
            bot = app.build_template_bot(automatic_one=True)
        self.assertEqual(bot._llms["default"].model, MODEL_ID)
        self.assertIn("openai-bridge", MODEL_VERSION)
        self.assertTrue(all(isinstance(bot._llms[role], OpenAiBridgeModel)
                            for role in ("default", "parser", "summarizer")))
        self.assertEqual(bot._llms["parser"].model, "openai/gpt-4o-mini")
        self.assertEqual(bot._llms["summarizer"].model, "openai/gpt-4o-mini")
        self.assertEqual(bot.get_llm("researcher"), "perplexity-search")
        self.assertTrue(bot.skip_previously_forecasted_questions)
        self.assertEqual((bot.research_reports_per_question, bot.predictions_per_research_report), (1, 3))

    def test_personal_or_expired_pilot_key_cannot_supply_dedicated_binding(self):
        env = self.approved_env()
        del env["VRCHCAB_OPENAI_BRIDGE_KEY"]
        env.update({"OPENAI_API_KEY": "sk-" + "old-personal" * 8,
                    "VRCHCAB_OPENAI_TEST_KEY": "sk-" + "ended-pilot" * 8,
                    "GITHUB_REPOSITORY": "mcabejsek-creator/metac-bot-template",
                    "GITHUB_TOKEN": "offline-github-token", "METACULUS_TOKEN": "M" * 40})
        with patch.dict("os.environ", env, clear=True):
            with self.assertRaises(Exception):
                app.build_template_bot(automatic_one=True)

    def scan(self, seasonal, mini):
        calls = []
        def fake_scan(client, tournament, **kwargs):
            calls.append(tournament)
            return seasonal if tournament == 33121 else mini
        self.start_patch(patch.object(app, "scan_open_tournament", fake_scan))
        self.start_patch(patch.object(app, "BoundedPostReader", lambda *_: object()))
        self.start_patch(patch.object(app, "deduplicate_tournaments", lambda a, b: (a, b)))
        self.start_patch(patch.object(app, "select_one_automatic_candidate",
                                      lambda a, b: select_one_automatic_candidate(a, b, now=NOW)))
        return calls

    def search_client(self):
        client = SimpleNamespace(preflight=Mock(return_value={
            "blocked_post_ids": [], "remaining_usd": "5.00",
            "reserved_last_seven_days_usd": "0.00", "weekly_target_usd": "5.00",
        }))
        self.start_patch(patch("fixed_search_research.FixedSearchClient.from_environment", return_value=client))
        return client

    async def test_empty_inventory_never_initializes_bridge_or_queries_funding(self):
        bot = self.bot()
        bot._openai_bridge = SimpleNamespace()
        calls = self.scan([], [])
        with patch("openai_bridge_configuration.prepare_openai_bridge", side_effect=AssertionError("No bridge I/O")), \
             patch.object(app, "verify_sponsored_openrouter_credit", side_effect=AssertionError("No credit GET")):
            self.assertEqual(await app.forecast_for_mode(bot, "tournament", automatic_one=True), [])
        self.assertEqual(calls, [33121, app.MetaculusClient.CURRENT_MINIBENCH_ID])

    def test_partial_research_allowance_stops_before_another_paid_plan(self):
        from datetime import datetime, timezone
        bridge = Mock()
        with patch("openai_bridge_configuration.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 16, tzinfo=timezone.utc)
            for remaining in ("0.15356605", "0.27033599", "0.32440319"):
                bridge.budget.preflight.return_value = {"remaining_usd": "0.50", "admission_room_usd": remaining}
                with self.subTest(remaining=remaining), self.assertRaises(OpenAIBridgeBudgetExhausted):
                    prepare_openai_bridge(bridge)
            bridge.budget.preflight.return_value = {"admission_room_usd": "0.3244032"}
            self.assertEqual(prepare_openai_bridge(bridge)["admission_room_usd"], "0.3244032")
        bridge.budget.reserve.assert_not_called()
        bridge.request.assert_not_called()

    async def test_incomplete_second_inventory_cannot_initialize_bridge(self):
        bot = self.bot()
        bot._openai_bridge = SimpleNamespace()
        with patch.object(app, "BoundedPostReader", lambda *_: object()), \
             patch.object(app, "scan_open_tournament", side_effect=[
                 [atomic(post_id=980, qid=780)], RuntimeError("incomplete inventory"),
             ]), \
             patch("openai_bridge_configuration.prepare_openai_bridge", side_effect=AssertionError("No bridge I/O")):
            with self.assertRaisesRegex(RuntimeError, "incomplete inventory"):
                await app.forecast_for_mode(bot, "tournament", automatic_one=True)

    async def test_bridge_quarantine_precedes_selection_and_no_donation_fallback(self):
        blocked = atomic(post_id=981, qid=781, hours_left=4)
        safe = atomic(post_id=982, qid=782, hours_left=6)
        calls = self.scan([blocked, safe], [])
        bot = self.bot()
        self.search_client()
        bridge = bot._openai_bridge = SimpleNamespace(activate_post=Mock(), known_pause_error=None)
        submitted = []
        def prepare(client):
            self.assertIs(client, bridge)
            self.assertEqual(calls, [33121, app.MetaculusClient.CURRENT_MINIBENCH_ID])
            return {"blocked_post_ids": [981], "remaining_usd": "10.00"}
        async def forecast(questions, return_exceptions):
            bridge.activate_post.assert_called_once_with(982)
            submitted.extend(questions)
            return questions
        with patch("openai_bridge_configuration.prepare_openai_bridge", prepare), \
             patch.object(app, "verify_sponsored_openrouter_credit", side_effect=AssertionError("No provider fallback")), \
             patch.object(bot, "forecast_questions", forecast):
            self.assertEqual(await app.forecast_for_mode(bot, "tournament", automatic_one=True), [safe])
        self.assertEqual(submitted, [safe])

    async def test_known_expiry_pauses_before_research_but_broken_ledger_fails(self):
        self.scan([atomic(post_id=983, qid=783)], [])
        for error, paused in ((OpenAIBridgeExpired("expired"), True),
                              (OpenAIBridgeBudgetUnavailable("broken ledger"), False)):
            bot = self.bot()
            bot._openai_bridge = SimpleNamespace()
            with self.subTest(paused=paused), \
                 patch("openai_bridge_configuration.prepare_openai_bridge", side_effect=error), \
                 patch("fixed_search_research.FixedSearchClient.from_environment", side_effect=AssertionError("No research")), \
                 patch("openai_bridge_configuration.record_openai_bridge_pause") as marker:
                if paused:
                    self.assertEqual(await app.forecast_for_mode(bot, "tournament", automatic_one=True), [])
                    marker.assert_called_once_with(error)
                else:
                    with self.assertRaises(OpenAIBridgeBudgetUnavailable):
                        await app.forecast_for_mode(bot, "tournament", automatic_one=True)
                    marker.assert_not_called()

    async def test_swallowed_model_failure_cannot_save_or_publish_partial_report(self):
        self.model()
        sink = LocalMetaculus()
        bot = self.bot(publish_reports_to_metaculus=True, metaculus_client=sink)
        denied = Mock(side_effect=OpenAIBridgeBudgetUnavailable("model attempt failed"))
        bot._openai_bridge = SimpleNamespace(assert_publishable=denied)
        q = question("japanese_diet")
        result = await bot.forecast_questions([q], return_exceptions=True)
        # ForecastBot wraps per-question exceptions; the boundary still must
        # reject the report before any durable publication plan or POST.
        self.assertIsInstance(result[0], RuntimeError)
        self.assertIn("model attempt failed", str(result[0]))
        denied.assert_called_once_with(q.id_of_post)
        self.assertEqual((sink.forecasts, sink.comments), ([], []))
        self.assertEqual(self.publication_store.steps(bot._publication_key(q)), [])

    async def test_late_known_cap_pauses_but_technical_error_remains_failed(self):
        self.scan([atomic(post_id=985, qid=785)], [])
        self.search_client()
        failure = RuntimeError("SDK-wrapped question failure")
        for known in (OpenAIBridgeBudgetExhausted("cap"), None):
            bot = self.bot()
            bot._openai_bridge = SimpleNamespace(activate_post=Mock(), known_pause_error=known)
            async def fail(questions, return_exceptions):
                return [failure]
            with self.subTest(known_pause=known is not None), \
                 patch("openai_bridge_configuration.prepare_openai_bridge", return_value={"blocked_post_ids": []}), \
                 patch("openai_bridge_configuration.record_openai_bridge_pause") as marker, \
                 patch.object(bot, "forecast_questions", fail):
                result = await app.forecast_for_mode(bot, "tournament", automatic_one=True)
                if known is not None:
                    self.assertEqual(result, [])
                    marker.assert_called_once_with(known)
                else:
                    self.assertEqual(result, [failure])
                    marker.assert_not_called()

    async def test_clean_bridge_report_keeps_existing_single_publication_path(self):
        self.model()
        sink = LocalMetaculus()
        bot = self.bot(publish_reports_to_metaculus=True, metaculus_client=sink)
        approved = Mock()
        bot._openai_bridge = SimpleNamespace(assert_publishable=approved)
        q = question("japanese_diet")
        await bot.forecast_questions([q])
        approved.assert_called_once_with(q.id_of_post)
        self.assertEqual((len(sink.forecasts), len(sink.comments)), (1, 1))

    def test_pause_output_is_machine_visible_and_never_claims_actual_balance(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "outputs"
            summary = Path(temp) / "summary"
            captured = io.StringIO()
            with redirect_stdout(captured):
                result = record_openai_bridge_pause(OpenAIBridgeBudgetExhausted("cap"), environ={
                    "GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(output),
                    "GITHUB_STEP_SUMMARY": str(summary),
                })
            self.assertEqual(result["funding_source"], BRIDGE_SOURCE)
            self.assertFalse(result["provider_balance_verified"])
            self.assertEqual(result["verified_forecasts"], 0)
            self.assertIn("funding_status=paused\n", output.read_text())
            self.assertIn("not a live grant-balance", summary.read_text())
            self.assertIn("AUTOMATIC_RUN_STATUS", captured.getvalue())
        with self.assertRaises(OpenAIBridgeConfigurationError):
            record_openai_bridge_pause(OpenAIBridgeExpired("expired"), environ={"GITHUB_ACTIONS": "true"})
        with self.assertRaises(OpenAIBridgeConfigurationError):
            record_openai_bridge_pause(OpenAIBridgeBudgetUnavailable("unavailable"), environ={})
