"""Lifetime accounting for the December OpenAI credit bridge.

Every model POST needs its own acknowledged full reservation. Only validated,
durable receipts settle to uncached usage plus a 20% safety margin. Original
reservations and receipts remain intact across restarts and month boundaries.
This ledger measures the application allowance, independently of billing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import re
import threading
import time
import uuid


BRIDGE_ID = "openai-credit-bridge-20261214-v1"
TOTAL_BUDGET_USD = Decimal("10.00")
USAGE_MULTIPLIER = Decimal("1.20")
STARTS_AT = datetime(2026, 12, 14, tzinfo=timezone.utc)
ENDS_AT = datetime(2027, 1, 9, tzinfo=timezone.utc)
MAX_INPUT_TOKENS = 101_024
INPUT_TOKEN_OVERHEAD = 1_024
MAX_REQUESTS = 4_096
RESOURCE = "vrchcab:" + BRIDGE_ID
MARKER = "openai_credit_bridge_20261214_v1"
SCHEMA_VERSION = 1

# Standard uncached text prices. No cache discount funds another request.
# Kept local and fixed for this finite campaign, never read from a model name
# supplied by a response or from an automatically refreshed price catalog.
_MODEL_PRICES = {
    "gpt-4.1": (Decimal("2.00"), Decimal("8.00"), 8_192),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60"), 16_384),
}


class OpenAIBridgeBudgetUnavailable(RuntimeError):
    """Fixed safe diagnostic; never include credentials or provider bodies."""


class OpenAIBridgeBudgetExhausted(OpenAIBridgeBudgetUnavailable):
    pass


class OpenAIBridgeExpired(OpenAIBridgeBudgetUnavailable):
    pass


class OpenAIBridgeRequestUncertain(OpenAIBridgeBudgetUnavailable):
    pass


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _stamp(value):
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None):
        raise OpenAIBridgeBudgetUnavailable("Bridge requires an aware UTC clock")
    return value.astimezone(timezone.utc)


def _time_text(value):
    return _stamp(value).isoformat().replace("+00:00", "Z")


def _parse_time(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise OpenAIBridgeBudgetUnavailable("Bridge reservation timestamp is invalid")
    try:
        parsed = _stamp(datetime.fromisoformat(value[:-1] + "+00:00"))
    except (ValueError, TypeError, OverflowError):
        raise OpenAIBridgeBudgetUnavailable("Bridge reservation timestamp is invalid") from None
    if _time_text(parsed) != value:
        raise OpenAIBridgeBudgetUnavailable("Bridge reservation timestamp is not canonical UTC")
    return parsed


def _post_id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise OpenAIBridgeBudgetUnavailable("Bridge post identifier is invalid")
    return value


def model_priced_cost(model, input_tokens, output_tokens):
    """Standard uncached estimate at the fixed campaign rates."""
    if not isinstance(model, str) or model not in _MODEL_PRICES:
        raise OpenAIBridgeBudgetUnavailable("Bridge model is not approved")
    input_price, output_price, maximum_output = _MODEL_PRICES[model]
    if (type(input_tokens) is not int or type(output_tokens) is not int
            or not 0 <= input_tokens <= MAX_INPUT_TOKENS
            or not 0 <= output_tokens <= maximum_output):
        raise OpenAIBridgeBudgetUnavailable("Bridge token bounds are invalid")
    return (input_tokens * input_price + output_tokens * output_price) / Decimal(1_000_000)


def _request_cost(model, input_token_bound, max_output_tokens):
    cost = model_priced_cost(model, input_token_bound, max_output_tokens)
    if input_token_bound < 1 or max_output_tokens < 1:
        raise OpenAIBridgeBudgetUnavailable("Bridge request bounds must be positive")
    return cost


MIN_PRIMARY_REQUEST_RESERVE_USD = model_priced_cost("gpt-4.1", INPUT_TOKEN_OVERHEAD, 8_192)
MIN_PRIMARY_WITH_MARGIN_USD = MIN_PRIMARY_REQUEST_RESERVE_USD * USAGE_MULTIPLIER


def _request_digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise OpenAIBridgeBudgetUnavailable("Bridge request digest is invalid")
    return value


def _policy():
    return {
        "schema_version": SCHEMA_VERSION,
        "bridge_id": BRIDGE_ID,
        "ceiling_usd": str(TOTAL_BUDGET_USD),
        "starts_at": _time_text(STARTS_AT),
        "expires_at": _time_text(ENDS_AT),
    }


def _empty_state():
    return {**_policy(), "requests": {}}


def _usage_for(model, usage, *, input_token_bound, max_output_tokens):
    if (not isinstance(usage, dict)
            or set(usage) != {"input_tokens", "output_tokens"}):
        raise OpenAIBridgeBudgetUnavailable("Bridge response usage is invalid")
    estimate = model_priced_cost(model, usage["input_tokens"], usage["output_tokens"])
    # Successful calls on this route require nonempty input and output text.
    if (not 0 < usage["input_tokens"] <= input_token_bound
            or not 0 < usage["output_tokens"] <= max_output_tokens):
        raise OpenAIBridgeBudgetUnavailable("Bridge usage is outside the reserved bounds")
    return {**usage, "uncached_estimate_usd": format(estimate, "f")}, estimate


_ROW_KEYS = frozenset({
    "post_id", "request_digest", "model", "input_token_bound",
    "max_output_tokens", "reserved_usd", "reserved_at", "state",
    "completed_at", "usage",
})


@dataclass(frozen=True)
class Allowance:
    """Derived from authenticated rows. Never persist a separate, mutable balance."""

    gross_reserved: Decimal
    confirmed: Decimal
    pending: Decimal

    @property
    def accounted(self):
        return self.confirmed * USAGE_MULTIPLIER + self.pending

    @property
    def admission_room(self):
        # All outstanding calls could settle simultaneously at their full
        # bounds. Keep room for their margins before admitting another call.
        return max(Decimal(0), TOTAL_BUDGET_USD - (self.confirmed + self.pending) * USAGE_MULTIPLIER)

    def summary(self):
        return {
            "reserved_usd": format(self.gross_reserved, "f"),
            "completed_receipt_estimate_usd": format(self.confirmed, "f"),
            "completed_margin_usd": format(self.confirmed * (USAGE_MULTIPLIER - 1), "f"),
            "unfinished_reserved_usd": format(self.pending, "f"),
            "accounted_usd": format(self.accounted, "f"),
            "remaining_usd": format(TOTAL_BUDGET_USD - self.accounted, "f"),
            "admission_room_usd": format(self.admission_room, "f"),
        }


def _validate_state(state, *, current=None):
    policy = _policy()
    if (not isinstance(state, dict) or set(state) != {*policy, "requests"}
            or any(state.get(key) != value or type(state.get(key)) is not type(value)
                   for key, value in policy.items())
            or not isinstance(state["requests"], dict)
            or len(state["requests"]) > MAX_REQUESTS):
        raise OpenAIBridgeBudgetUnavailable("Bridge ledger policy or format is invalid")
    gross = confirmed = pending = Decimal("0")
    blocked = set()
    for request_id, row in state["requests"].items():
        if (not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
                or not isinstance(row, dict) or set(row) != _ROW_KEYS):
            raise OpenAIBridgeBudgetUnavailable("Bridge reservation format is invalid")
        post_id = _post_id(row["post_id"])
        _request_digest(row["request_digest"])
        cost = _request_cost(row["model"], row["input_token_bound"], row["max_output_tokens"])
        if row["reserved_usd"] != format(cost, "f"):
            raise OpenAIBridgeBudgetUnavailable("Bridge reservation price is invalid")
        reserved_at = _parse_time(row["reserved_at"])
        if not STARTS_AT <= reserved_at < ENDS_AT:
            raise OpenAIBridgeBudgetUnavailable("Bridge reservation is outside its campaign")
        if current is not None and reserved_at > current:
            raise OpenAIBridgeBudgetUnavailable("Bridge budget clock moved backwards")
        if row["state"] == "reserved":
            if row["completed_at"] is not None or row["usage"] is not None:
                raise OpenAIBridgeBudgetUnavailable("Unfinished bridge reservation has a receipt")
            blocked.add(post_id)
            pending += cost
        elif row["state"] == "complete":
            completed_at = _parse_time(row["completed_at"])
            if completed_at < reserved_at or (current is not None and completed_at > current):
                raise OpenAIBridgeBudgetUnavailable("Bridge completion timestamp is invalid")
            usage = row["usage"]
            if (not isinstance(usage, dict)
                    or set(usage) != {"input_tokens", "output_tokens", "uncached_estimate_usd"}):
                raise OpenAIBridgeBudgetUnavailable("Bridge completion receipt is invalid")
            expected, estimate = _usage_for(row["model"], {
                "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
            }, input_token_bound=row["input_token_bound"], max_output_tokens=row["max_output_tokens"])
            if usage != expected:
                raise OpenAIBridgeBudgetUnavailable("Bridge completion price is invalid")
            confirmed += estimate
        else:
            raise OpenAIBridgeBudgetUnavailable("Bridge reservation state is invalid")
        gross += cost
    allowance = Allowance(gross, confirmed, pending)
    if allowance.accounted > TOTAL_BUDGET_USD:
        raise OpenAIBridgeBudgetUnavailable("Bridge ledger exceeds its lifetime allocation")
    return allowance, blocked


def _unique_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate ledger field")
        value[key] = item
    return value


class GitHubBridgeStorage:
    """New encrypted sidecar in an ALREADY valid publication journal.

    ``initialize_once`` is an explicit activation operation, separate from
    ``load``. It never initializes the root journal, changes its scope, clears
    reservations or changes the ended Sol experiment. Missing registered state
    fails closed. An interrupted creation can only register the existing,
    authenticated, policy-matching sidecar; it cannot replace it with emptiness.
    """

    def __init__(self, publication_store):
        self.store = publication_store
        self.contents = publication_store.contents.at_path(
            publication_store.contents.path + "." + BRIDGE_ID + ".enc")
        self.codec = publication_store.codec

    def _marker(self):
        return {**_policy(), "path": self.contents.path}

    def _manifest(self):
        try:
            manifest, sha = self.store._manifest()
        except Exception:
            raise OpenAIBridgeBudgetUnavailable("Existing publication journal is unavailable") from None
        if MARKER in manifest:
            expected = self._marker()
            marker = manifest[MARKER]
            if (not isinstance(marker, dict) or set(marker) != set(expected)
                    or any(marker[key] != value or type(marker[key]) is not type(value)
                           for key, value in expected.items())):
                raise OpenAIBridgeBudgetUnavailable("Bridge manifest marker does not match the fixed campaign")
        return manifest, sha

    def _read_sidecar(self):
        # Preserve MissingStateFile for the explicit initialization decision.
        raw, sha = self.contents.read()
        try:
            state = json.loads(self.codec.decode(raw, RESOURCE), object_pairs_hook=_unique_pairs)
            _validate_state(state)
        except Exception:
            raise OpenAIBridgeBudgetUnavailable("Encrypted bridge ledger is invalid; never reset it") from None
        return state, sha

    def initialize_once(self):
        """Create only this fixed campaign, under the existing global run lock."""
        from github_publication import MissingStateFile

        manifest, _ = self._manifest()
        try:
            self._read_sidecar()
        except MissingStateFile:
            if MARKER in manifest:
                raise OpenAIBridgeBudgetUnavailable("Registered bridge ledger is missing; never recreate it") from None
            try:
                self.contents.create(self.codec.encode(_encoded(_empty_state()), RESOURCE))
            except Exception:
                raise OpenAIBridgeBudgetUnavailable("Bridge initialization was not acknowledged; no model permit") from None
        except OpenAIBridgeBudgetUnavailable:
            raise
        except Exception:
            raise OpenAIBridgeBudgetUnavailable("Bridge ledger is unavailable; no initialization permitted") from None
        manifest, sha = self._manifest()
        if MARKER not in manifest:
            manifest[MARKER] = self._marker()
            try:
                self.store.contents.compare_and_swap(sha, self.codec.encode(_encoded(manifest)))
            except Exception:
                raise OpenAIBridgeBudgetUnavailable("Bridge registration was not acknowledged; no model permit") from None
        # Read back the registered sidecar, rather than returning an empty local
        # object as proof of a remote creation or a possibly stale existing read.
        self.load()

    def load(self):
        from github_publication import MissingStateFile

        manifest, _ = self._manifest()
        if MARKER not in manifest:
            raise OpenAIBridgeBudgetUnavailable("Bridge ledger has not been explicitly initialized")
        try:
            return self._read_sidecar()
        except MissingStateFile:
            raise OpenAIBridgeBudgetUnavailable("Registered bridge ledger is missing; never recreate it") from None
        except OpenAIBridgeBudgetUnavailable:
            raise
        except Exception:
            raise OpenAIBridgeBudgetUnavailable("Bridge ledger is unavailable; no model permit") from None

    def save(self, state, sha):
        _validate_state(state)
        try:
            sealed = self.codec.encode(_encoded(state), RESOURCE)
            self.contents.compare_and_swap(sha, sealed)
        except Exception:
            raise OpenAIBridgeBudgetUnavailable("Bridge checkpoint was not acknowledged; no further model permit") from None


@dataclass(frozen=True)
class OpenAIBridgeReservation:
    request_id: str
    post_id: int
    request_digest: str
    model: str
    input_token_bound: int
    max_output_tokens: int
    reserved_usd: str


class OpenAIBridgeBudget:
    """Shared, synchronous reservation manager; IO belongs in a bounded worker.

    The IO lock spans each read/CAS transaction, never an HTTP model request.
    ``authorize_send`` and ``abandon`` do no network work. The caller must put
    ``authorize_send`` immediately before its one HTTP POST. SDK transport or
    validation retries each need a new reservation; an uncertain prior POST
    blocks all further requests for that post, including after a restart.
    """

    def __init__(self, storage, *, clock=None):
        self.storage = storage
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._io_lock = threading.RLock()
        self._permit_lock = threading.Lock()
        self._issued = {}
        self._authorized = set()
        self._completed = {}
        self._unacknowledged_completions = {}
        # Only a successfully acknowledged completion makes its exact previous
        # snapshot eligible for one read-only replication check in this process.
        self._superseded_completions = {}
        self._abandoned_posts = set()

    def _current(self):
        return _stamp(self.clock())

    def ensure_active(self):
        current = self._current()
        if current >= ENDS_AT:
            raise OpenAIBridgeExpired("OpenAI credit bridge has expired; no new model request")
        if current < STARTS_AT:
            raise OpenAIBridgeBudgetUnavailable("OpenAI credit bridge is not active yet")
        return current

    def _require_clean_post(self, post_id):
        _post_id(post_id)
        if post_id in self._abandoned_posts:
            raise OpenAIBridgeRequestUncertain("Bridge request outcome is uncertain; this post cannot continue")

    def _load(self, *, require_active=True):
        for attempt in range(2):
            current = self.ensure_active() if require_active else self._current()
            try:
                state, sha = self.storage.load()
            except OpenAIBridgeBudgetUnavailable:
                raise
            except Exception:
                raise OpenAIBridgeBudgetUnavailable("Bridge ledger read was not acknowledged") from None
            allowance, blocked = _validate_state(state, current=current)
            rows = state["requests"]
            # Other posts can use an independently read exact settlement
            # despite its lost write acknowledgement. The original post
            # stays quarantined at every admission and publication gate.
            if all(request_id in rows and (
                    rows[request_id] == self._completed.get(request_id, reserved)
                    or (handle.post_id in self._abandoned_posts
                        and request_id in self._unacknowledged_completions
                        and rows[request_id] == self._unacknowledged_completions[request_id]))
                   for request_id, (handle, reserved) in self._issued.items()):
                return state, sha, current, allowance, blocked
            # A matching revision and full payload prove that this process
            # already replaced this exact snapshot. It cannot grant a permit.
            # Re-read the remote branch once; never reconstruct it locally.
            previous = self._superseded_completions.get(sha)
            if attempt or previous is None or hashlib.sha256(_encoded(state)).digest() != previous:
                raise OpenAIBridgeRequestUncertain("Bridge readback conflicts with acknowledged requests")
            time.sleep(1)

    def preflight(self, post_id=None):
        if post_id is not None:
            self._require_clean_post(post_id)
        with self._io_lock:
            _, _, _, allowance, blocked = self._load()
            blocked |= self._abandoned_posts
            if post_id is not None and post_id in blocked:
                raise OpenAIBridgeRequestUncertain("Bridge post has an unfinished model request; no resend")
            if allowance.admission_room < MIN_PRIMARY_WITH_MARGIN_USD:
                raise OpenAIBridgeBudgetExhausted("OpenAI bridge cannot fund another primary model request")
            return {
                "bridge_id": BRIDGE_ID,
                "blocked_post_ids": sorted(blocked),
                **allowance.summary(),
                "ceiling_usd": str(TOTAL_BUDGET_USD),
                "expires_at": _time_text(ENDS_AT),
            }

    def reserve(self, post_id, request_digest, model, input_token_bound, max_output_tokens):
        self._require_clean_post(post_id)
        _request_digest(request_digest)
        cost = _request_cost(model, input_token_bound, max_output_tokens)
        with self._io_lock:
            state, sha, current, allowance, blocked = self._load()
            self._require_clean_post(post_id)
            if post_id in blocked:
                raise OpenAIBridgeRequestUncertain("Bridge post has an unfinished model request; no resend")
            if cost * USAGE_MULTIPLIER > allowance.admission_room:
                raise OpenAIBridgeBudgetExhausted("OpenAI bridge lifetime allocation cannot fund this request")
            if len(state["requests"]) >= MAX_REQUESTS:
                raise OpenAIBridgeBudgetUnavailable("OpenAI bridge request-record limit reached")
            request_id = uuid.uuid4().hex
            if request_id in state["requests"]:
                raise OpenAIBridgeBudgetUnavailable("Bridge request identity collision; no model permit")
            row = {
                "post_id": post_id,
                "request_digest": request_digest,
                "model": model,
                "input_token_bound": input_token_bound,
                "max_output_tokens": max_output_tokens,
                "reserved_usd": format(cost, "f"),
                "reserved_at": _time_text(current),
                "state": "reserved", "completed_at": None, "usage": None,
            }
            state["requests"][request_id] = row
            try:
                self.storage.save(state, sha)
            except Exception:
                # The PUT may have committed; never create a second permit in
                # this process merely because a later GET sees the new state.
                self._abandoned_posts.add(post_id)
                raise OpenAIBridgeBudgetUnavailable("Bridge reservation was not acknowledged; no model permit") from None
            self.ensure_active()  # A slow state write cannot authorize an expired POST.
            self._require_clean_post(post_id)
            handle = OpenAIBridgeReservation(request_id, post_id, request_digest,
                model, input_token_bound, max_output_tokens, row["reserved_usd"])
            with self._permit_lock:
                self._issued[request_id] = (handle, dict(row))
            return handle

    def _issued_handle(self, handle, *, require_authorized=False):
        if not isinstance(handle, OpenAIBridgeReservation):
            raise OpenAIBridgeBudgetUnavailable("Bridge reservation handle is invalid")
        entry = self._issued.get(handle.request_id)
        if entry is None or entry[0] is not handle or handle.request_id in self._completed:
            raise OpenAIBridgeBudgetUnavailable("Bridge reservation handle was not issued here or is already complete")
        if require_authorized and handle.request_id not in self._authorized:
            raise OpenAIBridgeBudgetUnavailable("Bridge response has no authorized model attempt")
        return entry[1]

    def authorize_send(self, handle):
        """Consume the in-process permit once, immediately before the HTTP POST."""
        self.ensure_active()
        with self._permit_lock:
            self._issued_handle(handle)
            self._require_clean_post(handle.post_id)
            if handle.request_id in self._authorized:
                raise OpenAIBridgeRequestUncertain("Bridge model attempt was already authorized; no resend")
            self._authorized.add(handle.request_id)

    def abandon(self, handle):
        """Fast cancellation latch; no IO and no wait for a ledger-write lock.

        The already durable reservation remains spent and unfinished. A valid
        provider receipt may finish persisting concurrently; this latch still
        forbids further calls/publication in this process. No caller receives
        permission to repeat the old POST in either case.
        """
        if isinstance(handle, OpenAIBridgeReservation):
            self._abandoned_posts.add(handle.post_id)

    def complete(self, handle, usage):
        """Settle through a durable receipt while preserving the original bound."""
        with self._permit_lock:
            expected = dict(self._issued_handle(handle, require_authorized=True))
        self._require_clean_post(handle.post_id)
        receipt, estimate = _usage_for(handle.model, usage,
            input_token_bound=handle.input_token_bound, max_output_tokens=handle.max_output_tokens)
        with self._io_lock:
            try:
                state, sha, current, _, _ = self._load(require_active=False)
            except OpenAIBridgeRequestUncertain:
                # A conflicting read must retain the previous reservation
                # mismatch latch even when a later GET changes its answer.
                self._abandoned_posts.add(handle.post_id)
                raise
            self._require_clean_post(handle.post_id)
            if state["requests"].get(handle.request_id) != expected:
                self._abandoned_posts.add(handle.post_id)
                raise OpenAIBridgeRequestUncertain("Bridge reservation changed; no further model permit")
            previous_snapshot = hashlib.sha256(_encoded(state)).digest()
            completed_row = {
                **expected, "state": "complete", "completed_at": _time_text(current), "usage": receipt,
            }
            state["requests"][handle.request_id] = completed_row
            try:
                self.storage.save(state, sha)
            except Exception:
                self._abandoned_posts.add(handle.post_id)
                self._unacknowledged_completions[handle.request_id] = {**completed_row, "usage": dict(receipt)}
                raise OpenAIBridgeRequestUncertain("Bridge response checkpoint was not acknowledged; stop this post") from None
            with self._permit_lock:
                self._completed[handle.request_id] = {**completed_row, "usage": dict(receipt)}
                self._superseded_completions[sha] = previous_snapshot
            self._require_clean_post(handle.post_id)
        return estimate

    def assert_publishable(self, post_id):
        """Require a live campaign with no uncertain paid work for this post."""
        self._require_clean_post(post_id)
        with self._io_lock:
            _, _, _, _, blocked = self._load()
            if post_id in blocked:
                raise OpenAIBridgeRequestUncertain("Bridge post has an unfinished model request; no publication")
        # A completely funded forecast can still publish when its final request
        # leaves too little allocation to BEGIN the next forecast. It has no
        # further paid work to reserve, so do not call the primary-call preflight.
        self.ensure_active()
        self._require_clean_post(post_id)
