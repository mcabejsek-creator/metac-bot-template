"""Bounded, fail-closed tournament post pagination for the forecasting publisher.

No POST or model access here. Parsing delegates to the pinned forecasting-tools
question parser, preserving group-question semantics and forecast history.
Nothing in this module runs automatically when imported.
"""
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request

from question_context import effective_close, utc_date

API_BASE = "https://www.metaculus.com/api"
PAGE_SIZE = 100
MAX_PAGES_PER_TOURNAMENT = 5
MIN_GET_SPACING_SECONDS = 6.0
MAX_RESPONSE_BYTES = 15_000_000
SUPPORTED_TOURNAMENTS = (33121, "minibench")


class IncompleteQuestionScan(RuntimeError):
    """A partial inventory must never be handed to the publisher."""


class InventoryRateLimited(IncompleteQuestionScan):
    """The authenticated inventory GET returned 429 with a known cooldown."""

    def __init__(self, retry_epoch, hold_days=None):
        if type(retry_epoch) is not int or retry_epoch <= 0:
            raise ValueError("Invalid inventory cooldown timestamp")
        if hold_days is not None and (type(hold_days) is not int or not 1 <= hold_days <= 90):
            raise ValueError("Invalid provider hold retention")
        super().__init__("Rate limited; no retry")
        self.retry_epoch = retry_epoch
        self.hold_days = hold_days

    def record_initial_scan(self):
        if os.environ.get("GITHUB_ACTIONS") != "true":
            return
        marker = Path(os.environ["RUNNER_TEMP"]) / "vrchcab-inventory-cooldown.txt"
        marker.write_text(f"{self.retry_epoch}\n", encoding="ascii")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"inventory_retry_epoch={self.retry_epoch}\n")
            if self.hold_days is not None:
                output.write(f"inventory_hold_days={self.hold_days}\n")


def _inventory_rate_limit(headers):
    """Accept an absent header, one delta in seconds or one canonical HTTP date."""
    invalid = IncompleteQuestionScan("Rate limited; unverified Retry-After; no retry")
    if headers is None:
        raise invalid
    values = [value for key, value in headers.items() if key.lower() == "retry-after"]
    observed = time.time()
    now = math.ceil(observed)
    if not values:
        return InventoryRateLimited(now)
    if len(values) != 1 or not isinstance(values[0], str):
        raise invalid
    value = values[0].strip(" \t")
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        delay = int(value)
        epoch = now + delay
        future_hold = delay > 0
    else:
        try:
            date = parsedate_to_datetime(value)
            if format_datetime(date, usegmt=True) != value:
                raise ValueError()
            absolute = int(date.timestamp())
            epoch = max(now, absolute)
            future_hold = absolute > observed
        except (ValueError, TypeError, OverflowError, OSError):
            raise invalid from None
    # GitHub measures retention from the run start. The extra day covers the
    # producing job (at most one hour) and the upward rounding of the deadline.
    hold_days = 1 + max(1, math.ceil((epoch - now) / 86400)) if future_hold else None
    if hold_days is not None and hold_days > 90:
        raise invalid
    return InventoryRateLimited(epoch, hold_days)


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise IncompleteQuestionScan("Metaculus redirect rejected")


class BoundedPostReader:
    """Authenticated GET only: bounded payload, no redirects and no retries."""

    def __init__(self, client, *, clock=time.monotonic, sleep=time.sleep, opener=None):
        if getattr(client, "acting_user", None) is not None:
            raise IncompleteQuestionScan("Acting-user pagination not implemented safely")
        if getattr(client, "base_url", "").rstrip("/") != API_BASE:
            raise IncompleteQuestionScan("Unexpected Metaculus API host")
        token = getattr(client, "token", None)
        if not isinstance(token, str) or not token.strip():
            raise IncompleteQuestionScan("Missing Metaculus API credential")
        self._token = token.removeprefix("Token ").strip()
        self._clock, self._sleep = clock, sleep
        self._opener = opener or urllib.request.build_opener(_RejectRedirects())
        self._previous_start = None

    def __call__(self, tournament, offset):
        if tournament not in SUPPORTED_TOURNAMENTS:
            raise IncompleteQuestionScan("Unexpected tournament")
        if type(offset) is not int or offset < 0 or offset % PAGE_SIZE:
            raise IncompleteQuestionScan("Unexpected pagination offset")
        if self._previous_start is not None:
            gap = MIN_GET_SPACING_SECONDS - (self._clock() - self._previous_start)
            if gap > 0:
                self._sleep(gap)
        self._previous_start = self._clock()
        params = urllib.parse.urlencode((
            ("limit", str(PAGE_SIZE)), ("offset", str(offset)),
            ("order_by", "-published_at"), ("with_cp", "true"),
            ("include_conditional_cps", "true"), ("statuses", "open"),
            ("tournaments", str(tournament)),
        ))
        req = urllib.request.Request(
            API_BASE + "/posts/?" + params, method="GET",
            headers={"Authorization": "Token " + self._token,
                     "Accept": "application/json"},
        )
        try:
            with self._opener.open(req, timeout=18) as response:
                if response.status != 200:
                    raise IncompleteQuestionScan("Unexpected API status")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise IncompleteQuestionScan("Response too large")
                data = json.loads(body)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise _inventory_rate_limit(exc.headers) from None
            raise IncompleteQuestionScan("Metaculus GET failed") from None
        except (urllib.error.URLError, OSError, ValueError, UnicodeError) as exc:
            raise IncompleteQuestionScan("Metaculus GET/JSON failed") from None
        if not isinstance(data, dict) or "next" not in data:
            raise IncompleteQuestionScan("Unknown pagination envelope")
        rows = data.get("results")
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE or any(
            not isinstance(row, dict) for row in rows
        ):
            raise IncompleteQuestionScan("Invalid post page")
        if data["next"] is not None and not isinstance(data["next"], str):
            raise IncompleteQuestionScan("Invalid next marker")
        return rows, bool(data["next"])


def _validate_history(post):
    if post.get("notebook") is not None:
        return False
    conditional_branches = None
    if post.get("group_of_questions") is not None:
        group = post["group_of_questions"]
        leaves = group.get("questions") if isinstance(group, dict) else None
    elif post.get("conditional") is not None:
        conditional = post["conditional"]
        if not isinstance(conditional, dict):
            raise IncompleteQuestionScan("Malformed conditional post")
        conditional_branches = (
            conditional.get("question_yes"), conditional.get("question_no"),
        )
        leaves = [
            conditional.get(key)
            for key in ("condition", "condition_child", "question_yes", "question_no")
            if conditional.get(key) is not None
        ]
    else:
        leaves = [post.get("question")]
    if not isinstance(leaves, list) or not leaves:
        raise IncompleteQuestionScan("Missing forecastable subquestions")
    for leaf in leaves:
        if not isinstance(leaf, dict) or leaf.get("status") is None:
            raise IncompleteQuestionScan("Malformed question state")
        if leaf["status"] != "open":
            continue
        info = leaf.get("my_forecasts")
        if not isinstance(info, dict) or not isinstance(info.get("history"), list):
            raise IncompleteQuestionScan("Missing authoritative own-forecast history")
        # The pinned SDK defines already_forecasted from history alone. If the
        # same authenticated API record also advertises a latest forecast,
        # an empty history is not reliable evidence that this account has
        # never forecast this question. Refuse to select it for publication.
        # An absent/latest=None field is compatible with empty history.
        if not info["history"] and info.get("latest") is not None:
            raise IncompleteQuestionScan("Inconsistent own-forecast history and latest")
    if conditional_branches is not None:
        # The pinned SDK takes (yes.my_forecasts or no.my_forecasts).
        # A dict with an EMPTY history is truthy. A forecast only on the
        # "no" branch would therefore be misread as "never forecasted"
        # whenever the "yes" branch has an empty dict. Fail closed rather
        # than potentially publish a duplicate conditional forecast.
        states = []
        for branch in conditional_branches:
            if not isinstance(branch, dict):
                raise IncompleteQuestionScan("Malformed conditional branch")
            my = branch.get("my_forecasts")
            if not isinstance(my, dict) or not isinstance(my.get("history"), list):
                raise IncompleteQuestionScan("Missing authoritative conditional branch history")
            states.append(bool(my["history"]))
        if states[0] != states[1]:
            raise IncompleteQuestionScan("Conflicting conditional branch histories")
    return True


def _is_eligible(question, now):
    state = getattr(question, "state", None)
    state = getattr(state, "value", state)
    if state != "open":
        return False
    if not isinstance(getattr(question, "id_of_question", None), int):
        raise IncompleteQuestionScan("Missing subquestion ID")
    if not isinstance(getattr(question, "already_forecasted", None), bool):
        raise IncompleteQuestionScan("Unknown existing-forecast status")
    start = utc_date(getattr(question, "open_time", None))
    close = effective_close(question)
    if start is None or close is None:
        raise IncompleteQuestionScan("Missing question open/close time")
    return start <= now < close


def scan_open_tournament(client, tournament, *, read_page, now=None, max_pages=MAX_PAGES_PER_TOURNAMENT):
    """Return complete validated available questions or raise, never partial data.

    The CountlessLimitOffsetPagination API advertises 'next' beyond the end
    (Django count=infinity). Two consecutive raw empty pages establish the
    observed terminal condition; one empty page is NOT terminal, so sparse
    anomalies do not immediately hide later offset pages. A fully occupied
    page budget without an observed end is a hard failure.
    """
    if tournament not in SUPPORTED_TOURNAMENTS:
        raise IncompleteQuestionScan("Unsupported tournament")
    if type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES_PER_TOURNAMENT:
        raise IncompleteQuestionScan("Invalid GET budget")
    now = now or datetime.now(timezone.utc)
    now = utc_date(now)
    found = {}
    consecutive_empty_pages = 0
    for page in range(max_pages):
        rows, more = read_page(tournament, page * PAGE_SIZE)
        if not isinstance(rows, list) or type(more) is not bool:
            raise IncompleteQuestionScan("Invalid page transport response")
        if len(rows) > PAGE_SIZE or any(not isinstance(post, dict) for post in rows):
            raise IncompleteQuestionScan("Invalid post page")
        consecutive_empty_pages = consecutive_empty_pages + 1 if not rows else 0
        for post in rows:
            # API null placeholders do not identify a post variant. The pinned
            # SDK branches on key presence, so omit only absent variant values;
            # preserve every actual notebook/group/conditional and history field.
            post = {key: value for key, value in post.items()
                    if value is not None or key not in
                    ("notebook", "group_of_questions", "conditional")}
            if not _validate_history(post):
                continue
            try:
                questions = client._post_json_to_questions_while_handling_groups(
                    post, "unpack_subquestions"
                )
            except Exception:
                raise IncompleteQuestionScan("SDK failed to parse a post") from None
            if not isinstance(questions, list):
                raise IncompleteQuestionScan("Unexpected SDK parser result")
            for question in questions:
                if not _is_eligible(question, now):
                    continue
                qid = question.id_of_question
                if qid in found:
                    if found[qid].already_forecasted != question.already_forecasted:
                        raise IncompleteQuestionScan("Conflicting question history across pages")
                    continue
                found[qid] = question
        if not more or consecutive_empty_pages >= 2:
            return list(found.values())
    raise IncompleteQuestionScan("Pagination did not reach two empty pages within fixed GET cap")


def deduplicate_tournaments(first, second):
    """Preserve original tournament order; reject inconsistent cross-list history."""
    seen = {q.id_of_question: q for q in first}
    other = []
    for question in second:
        old = seen.get(question.id_of_question)
        if old is not None:
            if old.already_forecasted != question.already_forecasted:
                raise IncompleteQuestionScan("Conflicting cross-tournament history")
        else:
            seen[question.id_of_question] = question
            other.append(question)
    return first, other

