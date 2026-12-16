"""Bounded direct OpenAI models for an explicitly authorized temporary bridge.

This module does not select a funding source, read environment credentials, or
make a request during construction. All three model roles share one client and
one durable budget. The narrow text-only transport has no SDK retries, model
fallbacks, redirects, tools, or configurable destinations.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from forecasting_tools import GeneralLlm
from forecasting_tools.ai_models.ai_utils.response_types import TextTokenCostResponse
from forecasting_tools.ai_models.resource_managers.monetary_cost_manager import (
    MonetaryCostManager,
)
from forecasting_tools.ai_models.resource_managers.hard_limit_manager import (
    HardLimitExceededError,
)

from openai_bridge_budget import (
    OpenAIBridgeBudget,
    OpenAIBridgeBudgetExhausted,
    OpenAIBridgeBudgetUnavailable,
    OpenAIBridgeExpired,
    OpenAIBridgeRequestUncertain,
)
from runtime_limits import daemon_call


CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
MAX_REQUEST_BYTES = 100_000
INPUT_TOKEN_OVERHEAD = 1_024
MAX_RESPONSE_BYTES = 2_000_000
MAX_MESSAGES = 32
HTTP_DEADLINE_SECONDS = 90
LEDGER_DEADLINE_SECONDS = 60

_ROLES = {
    "default": ("gpt-4.1", 8_192, 0.3),
    "parser": ("gpt-4o-mini", 16_384, None),
    "summarizer": ("gpt-4o-mini", 16_384, None),
}
_RESPONSE_MODELS = {
    "gpt-4.1": frozenset({"gpt-4.1", "gpt-4.1-2025-04-14"}),
    "gpt-4o-mini": frozenset({"gpt-4o-mini", "gpt-4o-mini-2024-07-18"}),
}


class OpenAiBridgeModelError(RuntimeError):
    """Fixed safe diagnostics only; never include a provider body or key."""


def _request_error_category(error: BaseException) -> str:
    """Classify by known types only; never inspect exception text or context."""
    for kind, code in (
        (OpenAIBridgeBudgetExhausted, "budget_exhausted"),
        (OpenAIBridgeExpired, "authorization_expired"),
        (OpenAIBridgeRequestUncertain, "ledger_uncertain"),
        (OpenAIBridgeBudgetUnavailable, "ledger_unavailable"),
        (HardLimitExceededError, "sdk_cost_limit"),
        (httpx.TimeoutException, "transport_timeout"),
        (httpx.TransportError, "transport_error"),
        (TimeoutError, "deadline_exceeded"),
        (OSError, "io_error"),
    ):
        if isinstance(error, kind):
            return code
    return "unexpected_error"


def _messages(prompt: Any, system_prompt: str | None) -> list[dict[str, str]]:
    if isinstance(prompt, str):
        messages = [{"role": "user", "content": prompt}]
        if system_prompt is not None:
            messages.insert(0, {"role": "system", "content": system_prompt})
    elif isinstance(prompt, list) and system_prompt is None:
        messages = prompt
    else:
        raise OpenAiBridgeModelError("openai_bridge_text_input_required")
    if not 1 <= len(messages) <= MAX_MESSAGES:
        raise OpenAiBridgeModelError("openai_bridge_message_limit")
    for message in messages:
        if (type(message) is not dict or set(message) != {"role", "content"}
                or message["role"] not in {"user", "system", "assistant", "developer"}
                or not isinstance(message["content"], str)
                or not message["content"].strip()):
            raise OpenAiBridgeModelError("openai_bridge_text_input_required")
    # Copy before awaiting: callers must not be able to mutate a reserved request.
    return [dict(message) for message in messages]


def _payload(role: str, prompt: Any, system_prompt: str | None) -> tuple[bytes, str, int, int]:
    if role not in _ROLES:
        raise OpenAiBridgeModelError("openai_bridge_role_denied")
    model, output_limit, temperature = _ROLES[role]
    payload = {
        "model": model,
        "messages": _messages(prompt, system_prompt),
        "max_tokens": output_limit,
        "n": 1,
        "stream": False,
        "store": False,
        "service_tier": "default",
    }
    if temperature is not None:
        payload["temperature"] = temperature
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise OpenAiBridgeModelError("openai_bridge_invalid_text_payload") from None
    if len(raw) > MAX_REQUEST_BYTES:
        raise OpenAiBridgeModelError("openai_bridge_request_too_large_no_truncation")
    # A byte bound deliberately avoids a tokenizer estimate. The bounded
    # text-only messages have room for protocol framing in addition to every
    # serialized UTF-8 byte; cached-input discounts never buy more requests.
    return raw, model, len(raw) + INPUT_TOKEN_OVERHEAD, output_limit


def _json_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate_json_key")
        result[name] = value
    return result


def _nonfinite_json(_value):
    raise ValueError("nonfinite_json_value")


async def _post_once(raw: bytes, headers: dict[str, str]) -> dict:
    """One fixed HTTPS POST; the caller already durably reserved its cost."""
    async with asyncio.timeout(HTTP_DEADLINE_SECONDS):
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(HTTP_DEADLINE_SECONDS),
            follow_redirects=False,
            transport=httpx.AsyncHTTPTransport(retries=0),
        ) as client:
            async with client.stream("POST", CHAT_COMPLETIONS_URL,
                                     content=raw, headers=headers) as response:
                if response.status_code != 200:
                    # Do not read/log error bodies, Location values, or exceptions.
                    raise OpenAiBridgeModelError("openai_bridge_http_failure_no_retry")
                chunks = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise OpenAiBridgeModelError("openai_bridge_response_too_large")
                    chunks.append(chunk)
    try:
        result = json.loads(b"".join(chunks), object_pairs_hook=_json_object,
                            parse_constant=_nonfinite_json)
    except (ValueError, UnicodeError, TypeError):
        raise OpenAiBridgeModelError("openai_bridge_invalid_response_json") from None
    if type(result) is not dict:
        raise OpenAiBridgeModelError("openai_bridge_invalid_response_shape")
    return result


def _validated_completion(response: Any, model: str, input_bound: int,
                          output_limit: int) -> tuple[str, dict[str, int]]:
    if (type(response) is not dict or response.get("error") is not None
            or response.get("model") not in _RESPONSE_MODELS[model]
            or response.get("service_tier") not in (None, "default")):
        raise OpenAiBridgeModelError("openai_bridge_unexpected_response")
    choices = response.get("choices")
    if (type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict
            or type(choices[0].get("index")) is not int
            or choices[0].get("index") != 0
            or choices[0].get("finish_reason") != "stop"):
        raise OpenAiBridgeModelError("openai_bridge_incomplete_response")
    message = choices[0].get("message")
    if (type(message) is not dict or message.get("role") != "assistant"
            or not isinstance(message.get("content"), str) or not message["content"].strip()
            or message.get("refusal") not in (None, "")
            or message.get("tool_calls") not in (None, [])
            or message.get("function_call") is not None
            or message.get("audio") is not None):
        raise OpenAiBridgeModelError("openai_bridge_text_response_required")
    usage = response.get("usage")
    if (type(usage) is not dict
            or any(type(usage.get(name)) is not int for name in (
                "prompt_tokens", "completion_tokens", "total_tokens"))
            or not 0 <= usage["prompt_tokens"] <= input_bound
            or not 0 <= usage["completion_tokens"] <= output_limit
            or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]):
        raise OpenAiBridgeModelError("openai_bridge_invalid_usage")
    return message["content"], {
        "input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"],
    }


class OpenAiBridgeClient:
    """A single selected post, shared by every model role and parser retry."""

    def __init__(self, budget: OpenAIBridgeBudget, api_key: str,
                 organization_id: str, project_id: str,
                 transport: Callable[[bytes, dict[str, str]], Awaitable[dict]] | None = None):
        if (not isinstance(api_key, str) or not api_key.startswith("sk-proj-")
                or len(api_key) < 24 or any(character.isspace() for character in api_key)):
            raise OpenAiBridgeModelError("openai_bridge_project_key_required")
        if (not isinstance(organization_id, str)
                or re.fullmatch(r"org-[A-Za-z0-9]+", organization_id) is None
                or not isinstance(project_id, str)
                or re.fullmatch(r"proj_[A-Za-z0-9]+", project_id) is None):
            raise OpenAiBridgeModelError("openai_bridge_account_scope_required")
        if transport is not None and not callable(transport):
            raise OpenAiBridgeModelError("openai_bridge_invalid_transport")
        self.budget = budget
        self._api_key = api_key
        self._organization_id = organization_id
        self._project_id = project_id
        self._transport = _post_once if transport is None else transport
        self._post_id = None
        self._failed = False
        self._known_pause_error = None
        self._pending = 0
        self._completed_calls = 0
        self._call_lock = asyncio.Lock()

    @property
    def known_pause_error(self):
        """Only a first, verified budget/expiry failure can be a funding pause."""
        return self._known_pause_error

    def _latch(self, error):
        if not self._failed:
            if isinstance(error, (OpenAIBridgeBudgetExhausted, OpenAIBridgeExpired)):
                self._known_pause_error = error
            self._failed = True

    def activate_post(self, post_id: int) -> None:
        """Synchronous preflight; callers run it before entering model permits."""
        try:
            if self._failed or self._post_id is not None or type(post_id) is not int or post_id <= 0:
                raise OpenAiBridgeModelError("openai_bridge_post_activation_denied")
            self.budget.preflight(post_id)
            self._post_id = post_id
        except BaseException as error:
            self._latch(error)
            if isinstance(error, (OpenAIBridgeBudgetExhausted, OpenAIBridgeExpired,
                                  asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            raise OpenAiBridgeModelError("openai_bridge_post_activation_denied") from None

    def assert_publishable(self, post_id: int) -> None:
        """Protect publication even when the SDK tolerates a failed prediction."""
        try:
            if (self._failed or type(post_id) is not int or post_id != self._post_id
                    or self._pending or self._completed_calls < 1):
                raise OpenAiBridgeModelError("openai_bridge_publication_denied")
            self.budget.assert_publishable(post_id)
        except BaseException as error:
            self._latch(error)
            if isinstance(error, (OpenAIBridgeBudgetExhausted, OpenAIBridgeExpired)):
                raise
            if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            raise OpenAiBridgeModelError("openai_bridge_publication_denied") from None

    async def _ledger_call(self, function, *args):
        # get_llm already owns the bot's sole model-operation permit. Acquiring
        # _run_blocking here would deadlock. A daemon worker still inherits
        # cancellation checks and cannot keep interpreter shutdown alive.
        async with asyncio.timeout(LEDGER_DEADLINE_SECONDS):
            return await daemon_call(function, *args, on_finished=lambda: None)

    async def request(self, role: str, prompt: Any,
                      system_prompt: str | None = None) -> TextTokenCostResponse:
        handle = None
        phase = "queue"
        try:
            async with self._call_lock:
                if self._failed or self._post_id is None:
                    raise OpenAiBridgeModelError("openai_bridge_no_active_post")
                self._pending += 1
                try:
                    phase = "payload"
                    raw, model, input_bound, output_limit = _payload(role, prompt, system_prompt)
                    phase = "cost_preflight"
                    MonetaryCostManager.raise_error_if_limit_would_be_reached()
                    phase = "reserve"
                    handle = await self._ledger_call(
                        self.budget.reserve, self._post_id, hashlib.sha256(raw).hexdigest(),
                        model, input_bound, output_limit,
                    )
                    if self._failed:
                        raise OpenAiBridgeModelError("openai_bridge_post_already_failed")
                    phase = "authorize"
                    self.budget.authorize_send(handle)
                    phase = "transport"
                    response = await self._transport(raw, {
                        "Authorization": "Bearer " + self._api_key,
                        "OpenAI-Organization": self._organization_id,
                        "OpenAI-Project": self._project_id,
                        "Content-Type": "application/json",
                    })
                    phase = "validate_response"
                    answer, usage = _validated_completion(response, model, input_bound, output_limit)
                    phase = "complete"
                    cost = await self._ledger_call(self.budget.complete, handle, usage)
                    phase = "usage_accounting"
                    MonetaryCostManager.increase_current_usage_in_parent_managers(float(cost))
                    phase = "result"
                    result = TextTokenCostResponse(
                        data=answer, prompt_tokens_used=usage["input_tokens"],
                        completion_tokens_used=usage["output_tokens"],
                        total_tokens_used=sum(usage.values()), model="openai/" + model,
                        cost=float(cost),
                    )
                    self._completed_calls += 1
                    return result
                except BaseException as error:
                    # Latch before releasing the call lock, including cancellation.
                    self._latch(error)
                    if handle is not None:
                        try:
                            self.budget.abandon(handle)
                        except BaseException:
                            # The client is already latched; a diagnostic failure
                            # must not replace cancellation or permit another POST.
                            pass
                    raise
                finally:
                    self._pending -= 1
        except BaseException as error:
            self._latch(error)
            if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            if isinstance(error, OpenAiBridgeModelError):
                raise
            # Only fixed local phase/category labels leave this boundary. In
            # particular, provider errors can contain credentials and prompts.
            raise OpenAiBridgeModelError(
                "openai_bridge_request_failed_no_retry "
                f"phase={phase} category={_request_error_category(error)}"
            ) from None


class OpenAiBridgeModel(GeneralLlm):
    """SDK-compatible text/typed interface with one charged transport per call."""

    def __init__(self, client: OpenAiBridgeClient, role: str = "default"):
        if role not in _ROLES:
            raise OpenAiBridgeModelError("openai_bridge_role_denied")
        model, output_limit, temperature = _ROLES[role]
        super().__init__(model="openai/" + model, allowed_tries=1,
                         timeout=HTTP_DEADLINE_SECONDS, temperature=temperature,
                         max_tokens=output_limit)
        self._bridge_client = client
        self._bridge_role = role

    @property
    def max_serialized_prompt_bytes(self) -> int:
        """Room for JSON-escaped content in a single user message, excluding quotes."""
        example, *_ = _payload(self._bridge_role, "x", None)
        return MAX_REQUEST_BYTES - (len(example) - 1)

    async def invoke(self, prompt, system_prompt=None, **kwargs) -> str:
        if kwargs:
            error = OpenAiBridgeModelError("openai_bridge_parameter_denied")
            self._bridge_client._latch(error)
            raise error
        response = await self._bridge_client.request(self._bridge_role, prompt, system_prompt)
        return response.data

    async def _mockable_direct_call_to_model(self, prompt) -> TextTokenCostResponse:
        return await self._bridge_client.request(self._bridge_role, prompt)

    def to_dict(self) -> dict:
        # ForecastBot publishes this metadata. Never include a key, a client,
        # arbitrary kwargs, or account identifiers in its public explanations.
        model, output_limit, temperature = _ROLES[self._bridge_role]
        return {
            "original_model": "openai/" + model,
            "model": "openai/" + model,
            "allowed_tries": 1,
            "temperature": temperature,
            "timeout": HTTP_DEADLINE_SECONDS,
            "max_tokens": output_limit,
            "funding_source": "openai_bonus_bridge",
        }
