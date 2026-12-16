"""Offline boundary checks for every paid role of the dormant OpenAI bridge."""

import asyncio
import copy
import hashlib
import json
import threading
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch, sentinel

import httpx
from pydantic import BaseModel

import openai_bridge_model as bridge
from openai_bridge_budget import (
    ENDS_AT, OpenAIBridgeBudget, OpenAIBridgeBudgetExhausted,
    OpenAIBridgeExpired, _empty_state, model_priced_cost,
)
from runtime_limits import RuntimeLimitsMixin


NOW = datetime(2026, 12, 14, 20, tzinfo=timezone.utc)
KEY = "sk-proj-synthetic-only-not-a-real-secret"
ORGANIZATION = "org-SyntheticOnly"
PROJECT = "proj_SyntheticOnly"


class MemoryStorage:
    def __init__(self):
        self.state = _empty_state()
        self.revision = 0
        self.fail_save = False
        self.on_save = None

    def load(self):
        return copy.deepcopy(self.state), str(self.revision)

    def save(self, state, revision):
        if self.fail_save or revision != str(self.revision):
            raise RuntimeError("Synthetic lost storage acknowledgement")
        self.state = copy.deepcopy(state)
        self.revision += 1
        if self.on_save:
            self.on_save()


def completion(model="gpt-4.1", answer="Synthetic answer", **updates):
    return {
        "id": "chatcmpl-synthetic",
        "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": answer, "refusal": None,
        }}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
        "service_tier": "default",
        **updates,
    }


class ModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = NOW
        self.storage = MemoryStorage()
        self.budget = OpenAIBridgeBudget(self.storage, clock=lambda: self.now)
        self.posts = []

        async def transport(raw, headers):
            request = json.loads(raw)
            rows = list(self.storage.state["requests"].values())
            self.assertEqual(rows[-1]["state"], "reserved")
            self.assertEqual(rows[-1]["request_digest"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(rows[-1]["input_token_bound"], len(raw) + 1_024)
            self.posts.append((request, headers))
            return completion(model=request["model"])

        self.transport = transport
        self.client = bridge.OpenAiBridgeClient(
            self.budget, KEY, ORGANIZATION, PROJECT, transport=transport)
        self.client.activate_post(47074)

    def model(self, role="default"):
        return bridge.OpenAiBridgeModel(self.client, role)

    async def test_evidence_fit_uses_real_wire_size_before_any_reservation(self):
        from fixed_search_research import _synthesis_prompt
        model = self.model()
        limit = model.max_serialized_prompt_bytes
        self.assertEqual(len(bridge._payload("default", "x" * limit, None)[0]), bridge.MAX_REQUEST_BYTES)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            bridge._payload("default", "x" * (limit + 1), None)
        phases = [{"phase": phase, "evidence": {"sources": [
            {"url": "https://example.org/", "title": phase, "snippet": str(i) + 'ř🌍"\\\n' * 500}
            for i in range(10)]}} for phase in ("initial", "fact-check")]
        full = _synthesis_prompt("Criteria.\n\n", phases, None)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            bridge._payload("default", full, None)
        fitted = _synthesis_prompt("Criteria.\n\n", phases, limit)
        self.assertEqual(self.storage.state["requests"], {})
        self.assertEqual(self.posts, [])
        await model.invoke(fitted)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.storage.state["requests"]), 1)
        self.assertEqual(self.posts[0][0]["messages"][0]["content"], fitted)

    async def test_all_three_roles_have_one_durable_reservation_per_post_and_safe_metadata(self):
        from forecasting_tools.ai_models.resource_managers.monetary_cost_manager import MonetaryCostManager

        with MonetaryCostManager() as costs:
            for role in ["default"] * 7 + ["parser"] * 6 + ["summarizer"]:
                model = self.model(role)
                self.assertEqual(await model.invoke("Synthetic text"), "Synthetic answer")
                metadata = json.dumps(model.to_dict())
                for private in (KEY, ORGANIZATION, PROJECT):
                    self.assertNotIn(private, metadata)
                self.assertNotIn("api_key", model.litellm_kwargs)
                self.assertEqual(model.allowed_tries, 1)
        self.assertEqual(len(self.posts), 14)
        self.assertEqual(len(self.storage.state["requests"]), 14)
        self.assertTrue(all(row["state"] == "complete" for row in self.storage.state["requests"].values()))
        expected = 7 * model_priced_cost("gpt-4.1", 30, 10) + 7 * model_priced_cost("gpt-4o-mini", 30, 10)
        self.assertAlmostEqual(costs.current_usage, float(expected))
        reserved = sum(Decimal(row["reserved_usd"]) for row in self.storage.state["requests"].values())
        self.assertGreater(reserved, expected)
        self.assertEqual(Decimal(self.budget.preflight()["reserved_usd"]), reserved)
        self.assertEqual(Decimal(self.budget.preflight()["accounted_usd"]), expected * Decimal("1.20"))
        for request, headers in self.posts:
            self.assertEqual(request["n"], 1)
            self.assertFalse(request["stream"])
            self.assertFalse(request["store"])
            self.assertEqual(request["service_tier"], "default")
            self.assertNotIn("tools", request)
            self.assertEqual(headers["Authorization"], "Bearer " + KEY)
            self.assertEqual(headers["OpenAI-Organization"], ORGANIZATION)
            self.assertEqual(headers["OpenAI-Project"], PROJECT)
            if request["model"] == "gpt-4.1":
                self.assertEqual((request["temperature"], request["max_tokens"]), (0.3, 8_192))
            else:
                self.assertNotIn("temperature", request)
                self.assertEqual(request["max_tokens"], 16_384)
        self.client.assert_publishable(47074)

    async def test_real_sdk_parser_format_retries_each_reserve_and_share_the_client(self):
        from forecasting_tools.helpers.structure_output import structure_output

        class Output(BaseModel):
            probability: float

        answers = iter(["not valid JSON", '{"probability": 0.3}', '{"probability": 0.3}'])

        async def transport(raw, headers):
            self.posts.append(json.loads(raw))
            return completion("gpt-4o-mini", next(answers))

        self.client._transport = transport
        # Exercise the installed SDK helpers, with only their retry delay mocked.
        with patch("forecasting_tools.util.misc.asyncio.sleep", new=AsyncMock()):
            result = await structure_output(
                "Probability 0.3", Output, model=copy.copy(self.model("parser")),
                num_validation_samples=2,
            )
        self.assertEqual(result.probability, 0.3)
        self.assertEqual(len(self.posts), 3)
        self.assertEqual(len(self.storage.state["requests"]), 3)
        self.client.assert_publishable(47074)

    async def test_runtime_typed_copy_does_not_deadlock_its_single_operation_permit(self):
        class Base:
            def get_llm(_self, purpose="default", guarantee_type=None):
                return self.model("parser")

        class Owner(RuntimeLimitsMixin, Base):
            _max_concurrent_questions = 1

        async def transport(raw, headers):
            self.posts.append(json.loads(raw))
            return completion("gpt-4o-mini", "0.3")

        self.client._transport = transport
        async with asyncio.timeout(2):
            value = await Owner().get_llm("parser", "llm").invoke_and_return_verified_type("Number", float)
        self.assertEqual(value, 0.3)
        self.assertEqual(len(self.posts), 1)

    async def test_whole_serialized_utf8_payload_is_bounded_without_truncating(self):
        raw, _, _, _ = bridge._payload("default", "x", None)
        text = "x" * (bridge.MAX_REQUEST_BYTES - len(raw) + 1)
        self.assertEqual(len(bridge._payload("default", text, None)[0]), bridge.MAX_REQUEST_BYTES)
        await self.model().invoke(text)
        self.assertEqual(list(self.storage.state["requests"].values())[0]["input_token_bound"], 101_024)
        before = len(self.posts)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("č" * 50_000)
        self.assertEqual(len(self.posts), before)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model("parser").invoke("A later smaller prompt cannot clear the failure")
        self.assertEqual(len(self.posts), before)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            self.client.assert_publishable(47074)

    async def test_text_messages_preserve_system_context_but_deny_tools_and_images(self):
        await self.model().invoke("question", system_prompt="system context")
        self.assertEqual(self.posts[0][0]["messages"], [
            {"role": "system", "content": "system context"},
            {"role": "user", "content": "question"},
        ])
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke([{"role": "user", "content": [{"type": "image_url"}]}])
        self.assertEqual(len(self.posts), 1)

    async def test_failed_reservation_never_crosses_the_http_boundary(self):
        self.storage.fail_save = True
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("Synthetic question")
        self.assertEqual(self.posts, [])
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            self.client.assert_publishable(47074)

    async def test_lost_completion_ack_keeps_reservation_and_blocks_all_other_roles(self):
        async def transport(raw, headers):
            self.posts.append(json.loads(raw))
            self.storage.fail_save = True
            return completion()

        self.client._transport = transport
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("Synthetic question")
        self.assertEqual(list(self.storage.state["requests"].values())[0]["state"], "reserved")
        self.storage.fail_save = False
        for role in ("default", "parser", "summarizer"):
            with self.assertRaises(bridge.OpenAiBridgeModelError):
                await self.model(role).invoke("Do not retry")
        self.assertEqual(len(self.posts), 1)
        self.assertIsNone(self.client.known_pause_error)

    async def test_provider_timeout_never_leaks_body_or_retries_and_survives_restart(self):
        async def timeout(raw, headers):
            self.posts.append(json.loads(raw))
            raise httpx.ReadTimeout("sensitive provider body " + KEY)

        self.client._transport = timeout
        with self.assertRaises(bridge.OpenAiBridgeModelError) as caught:
            await self.model().invoke("Synthetic question")
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn("sensitive", str(caught.exception))
        restarted_budget = OpenAIBridgeBudget(self.storage, clock=lambda: self.now)
        restarted = bridge.OpenAiBridgeClient(restarted_budget, KEY, ORGANIZATION, PROJECT,
                                             transport=self.transport)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            restarted.activate_post(47074)
        self.assertEqual(len(self.posts), 1)

    async def test_cancellation_after_dispatch_retains_cost_and_prevents_publication(self):
        started = asyncio.Event()

        async def pending(raw, headers):
            self.posts.append(json.loads(raw))
            started.set()
            await asyncio.Future()

        self.client._transport = pending
        task = asyncio.create_task(self.model().invoke("Synthetic question"))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.storage.state["requests"].values())[0]["state"], "reserved")
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model("parser").invoke("Do not continue")
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            self.client.assert_publishable(47074)
        self.assertEqual(len(self.posts), 1)

    async def test_cancellation_during_durable_reservation_never_sends_after_late_save(self):
        started = asyncio.Event()
        release = threading.Event()
        finished = asyncio.Event()
        loop = asyncio.get_running_loop()

        def held_save():
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            loop.call_soon_threadsafe(finished.set)

        self.storage.on_save = held_save
        task = asyncio.create_task(self.model().invoke("Synthetic question"))
        await started.wait()
        task.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await finished.wait()
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("Do not send")
        self.assertEqual(self.posts, [])
        self.assertEqual(list(self.storage.state["requests"].values())[0]["state"], "reserved")

    async def test_expiry_between_reservation_and_send_and_known_pause_classification(self):
        self.storage.on_save = lambda: setattr(self, "now", ENDS_AT)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("Synthetic question")
        self.assertEqual(self.posts, [])
        self.assertIsInstance(self.client.known_pause_error, OpenAIBridgeExpired)

    async def test_exhaustion_is_a_known_pause_only_when_it_is_the_first_failure(self):
        pause = OpenAIBridgeBudgetExhausted("Bridge allocation exhausted")
        self.budget.reserve = Mock(side_effect=pause)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("Synthetic question")
        self.assertIs(self.client.known_pause_error, pause)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await self.model().invoke("later", tools=[])
        self.assertIs(self.client.known_pause_error, pause)
        self.assertEqual(self.posts, [])

    async def test_different_model_truncated_refused_and_out_of_bound_responses_fail_closed(self):
        cases = []
        changed = completion(model="gpt-4.1-unapproved-snapshot")
        cases.append(changed)
        changed = completion()
        changed["choices"][0]["finish_reason"] = "length"
        cases.append(changed)
        changed = completion()
        changed["choices"][0]["message"]["refusal"] = "refused"
        cases.append(changed)
        changed = completion()
        changed["choices"][0]["message"]["tool_calls"] = [{"function": {"name": "call"}}]
        cases.append(changed)
        changed = completion()
        changed["usage"] = {"prompt_tokens": 200_000, "completion_tokens": 10, "total_tokens": 200_010}
        cases.append(changed)
        changed = completion()
        changed["usage"] = {"prompt_tokens": 30, "completion_tokens": 8_193, "total_tokens": 8_223}
        cases.append(changed)
        changed = completion()
        changed["usage"]["prompt_tokens"] = True
        cases.append(changed)
        for prompt, answer in ((0, 10), (30, 0), (0, 0)):
            cases.append(completion(usage={"prompt_tokens": prompt, "completion_tokens": answer,
                                           "total_tokens": prompt + answer}))
        changed = completion()
        changed["service_tier"] = "priority"
        cases.append(changed)
        for response in cases:
            with self.subTest(response=response):
                storage = MemoryStorage()
                budget = OpenAIBridgeBudget(storage, clock=lambda: NOW)
                transport = AsyncMock(return_value=response)
                client = bridge.OpenAiBridgeClient(budget, KEY, ORGANIZATION, PROJECT, transport)
                client.activate_post(47074)
                model = bridge.OpenAiBridgeModel(client)
                with self.assertRaises(bridge.OpenAiBridgeModelError):
                    await model.invoke("Synthetic question")
                with self.assertRaises(bridge.OpenAiBridgeModelError):
                    await model.invoke("Do not retry")
                transport.assert_awaited_once()
                self.assertEqual(list(storage.state["requests"].values())[0]["state"], "reserved")
                with self.assertRaises(bridge.OpenAiBridgeModelError):
                    client.assert_publishable(47074)

    async def test_construction_and_inactive_post_cannot_use_an_ambient_key(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": KEY, "VRCHCAB_OPENAI_TEST_KEY": KEY}):
            with self.assertRaises(bridge.OpenAiBridgeModelError):
                bridge.OpenAiBridgeClient(self.budget, "", ORGANIZATION, PROJECT, self.transport)
        storage = MemoryStorage()
        budget = OpenAIBridgeBudget(storage, clock=lambda: NOW)
        inactive = bridge.OpenAiBridgeClient(budget, KEY, ORGANIZATION, PROJECT, self.transport)
        with self.assertRaises(bridge.OpenAiBridgeModelError):
            await bridge.OpenAiBridgeModel(inactive).invoke("No selected post")
        self.assertEqual(self.posts, [])
        self.assertEqual(storage.state["requests"], {})


class WireTests(unittest.IsolatedAsyncioTestCase):
    def fake_http(self, status, chunks):
        observations = {"requests": [], "body_read": False}

        class Response:
            status_code = status

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def aiter_bytes(self):
                observations["body_read"] = True
                for chunk in chunks:
                    yield chunk

        class Client:
            def __init__(self, **kwargs):
                observations["configuration"] = kwargs

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def stream(self, *args, **kwargs):
                observations["requests"].append((args, kwargs))
                return Response()

        return observations, Client

    async def test_fixed_destination_and_single_post_disable_redirects_and_transport_retries(self):
        observations, client = self.fake_http(200, [json.dumps(completion()).encode()])
        with patch.object(bridge.httpx, "AsyncClient", client), patch.object(
                bridge.httpx, "AsyncHTTPTransport", return_value=sentinel.transport) as transport:
            result = await bridge._post_once(b'{"synthetic":true}', {"Authorization": "Bearer synthetic"})
        self.assertEqual(result["model"], "gpt-4.1")
        transport.assert_called_once_with(retries=0)
        self.assertFalse(observations["configuration"]["follow_redirects"])
        self.assertEqual(len(observations["requests"]), 1)
        args, kwargs = observations["requests"][0]
        self.assertEqual(args, ("POST", "https://api.openai.com/v1/chat/completions"))
        self.assertEqual(kwargs["content"], b'{"synthetic":true}')

    async def test_error_or_redirect_response_never_reads_sensitive_body_or_follows_location(self):
        for status in (307, 400, 401, 429, 500):
            with self.subTest(status=status):
                observations, client = self.fake_http(status, [b"sensitive provider body"])
                with patch.object(bridge.httpx, "AsyncClient", client), patch.object(
                        bridge.httpx, "AsyncHTTPTransport", return_value=sentinel.transport):
                    with self.assertRaises(bridge.OpenAiBridgeModelError) as caught:
                        await bridge._post_once(b"{}", {"Authorization": KEY})
                self.assertEqual(len(observations["requests"]), 1)
                self.assertFalse(observations["body_read"])
                self.assertNotIn("sensitive", str(caught.exception))
                self.assertNotIn(KEY, str(caught.exception))

    async def test_oversized_duplicate_key_and_nonfinite_json_are_not_accepted(self):
        for raw in (b"x" * (bridge.MAX_RESPONSE_BYTES + 1), b'{"model":"a","model":"b"}',
                    b'{"usage":NaN}', b"[]", b"not JSON"):
            with self.subTest(size=len(raw)):
                observations, client = self.fake_http(200, [raw])
                with patch.object(bridge.httpx, "AsyncClient", client), patch.object(
                        bridge.httpx, "AsyncHTTPTransport", return_value=sentinel.transport):
                    with self.assertRaises(bridge.OpenAiBridgeModelError):
                        await bridge._post_once(b"{}", {"Authorization": KEY})
                self.assertEqual(len(observations["requests"]), 1)


if __name__ == "__main__":
    unittest.main()
