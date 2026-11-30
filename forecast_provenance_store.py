"""Passive, bounded receipts for newly generated automatic forecasts.

The separate branch/file must already exist. Receipt loss leaves attribution
unknown; it never changes a forecast, its journal, or permission to publish.
"""

import base64
import binascii
from datetime import datetime, timedelta, timezone
from hashlib import sha1
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request

from forecast_provenance import (
    MAX_ENTRIES, MAX_MANIFEST_BYTES, REPOSITORY, ProvenanceIndex,
    canonical_time, parse_manifest,
)
from runtime_limits import check_blocking_cancelled


BRANCH = "forecast-provenance"
PATH = "forecast-provenance.json"
API_URL = f"https://api.github.com/repos/{REPOSITORY}/contents/{PATH}"
WORKFLOW_REF = f"{REPOSITORY}/.github/workflows/run_bot_automatic.yaml@refs/heads/main"
BASIS = "verified_fresh_production_readback"
MAX_RESPONSE_BYTES = 1_500_000
REQUEST_TIMEOUT_SECONDS = 8
MAX_SECONDS = 20


class ProvenanceStoreUnavailable(RuntimeError):
    """Only fixed, non-sensitive reason codes may be used."""


def _blob_sha(raw):
    return sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ProvenanceStoreUnavailable("redirect_rejected")


class ProvenanceStore:
    """One GET and at most one blob-SHA conditional PUT; no automatic retry."""

    def __init__(self, *, environ=None, opener=None, clock=time.monotonic):
        environ = os.environ if environ is None else environ
        token = environ.get("GITHUB_TOKEN")
        if (environ.get("GITHUB_REPOSITORY") != REPOSITORY or not isinstance(token, str)
                or not token or any(ch.isspace() for ch in token)):
            raise ProvenanceStoreUnavailable("configuration_unavailable")
        self._token = token
        self._opener = opener or urllib.request.build_opener(_NoRedirects())
        self._clock = clock
        self._deadline = clock() + MAX_SECONDS
        self._reads = self._writes = 0

    def _request(self, method, body=None):
        check_blocking_cancelled()
        if self._clock() >= self._deadline:
            raise ProvenanceStoreUnavailable("deadline_exceeded")
        if method == "GET" and self._reads == 0 and self._writes == 0:
            self._reads += 1
            url = API_URL + "?ref=" + BRANCH
        elif method == "PUT" and self._reads == 1 and self._writes == 0:
            if (not isinstance(body, dict) or set(body) != {"branch", "sha", "message", "content"}
                    or body.get("branch") != BRANCH
                    or not isinstance(body.get("sha"), str)
                    or re.fullmatch(r"[0-9a-f]{40}", body["sha"]) is None
                    or not isinstance(body.get("content"), str) or not body["content"]):
                raise ProvenanceStoreUnavailable("write_target_rejected")
            self._writes += 1
            url = API_URL
        else:
            raise ProvenanceStoreUnavailable("request_bound_exceeded")
        request = urllib.request.Request(url, method=method,
            data=None if body is None else json.dumps(body, separators=(",", ":")).encode(),
            headers={"Authorization": "Bearer " + self._token,
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Cache-Control": "no-cache",
                     "User-Agent": "vrchcab-forecast-provenance"})
        try:
            with self._opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    raise ProvenanceStoreUnavailable("unexpected_http_status")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ProvenanceStoreUnavailable("response_too_large")
            if self._clock() >= self._deadline:
                raise ProvenanceStoreUnavailable("deadline_exceeded")
            return json.loads(raw)
        except ProvenanceStoreUnavailable:
            raise
        except (ValueError, TypeError, UnicodeError, RecursionError, OSError,
                urllib.error.URLError, http.client.HTTPException):
            raise ProvenanceStoreUnavailable("request_unavailable") from None

    def read(self):
        info = self._request("GET")
        try:
            if (not isinstance(info, dict) or info.get("type") != "file"
                    or info.get("path") != PATH or info.get("encoding") != "base64"
                    or not isinstance(info.get("content"), str)
                    or not isinstance(info.get("sha"), str)
                    or re.fullmatch(r"[0-9a-f]{40}", info["sha"]) is None):
                raise ValueError()
            raw = base64.b64decode(info["content"].replace("\n", "").replace("\r", ""), validate=True)
            if len(raw) > MAX_MANIFEST_BYTES or _blob_sha(raw) != info["sha"]:
                raise ValueError()
            document = json.loads(raw)
            parse_manifest(document)
            if document["evidence_basis"] != BASIS:
                raise ValueError()
        except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError, RecursionError):
            raise ProvenanceStoreUnavailable("invalid_ledger") from None
        return document, info["sha"]

    def append(self, receipt):
        candidate = {"schema_version": 1, "repository": REPOSITORY,
                     "evidence_basis": BASIS, "forecasts": [receipt]}
        parse_manifest(candidate)  # Validate before even reading GitHub.
        receipt = {**receipt, "forecast_at": canonical_time(receipt["forecast_at"])}
        document, previous_sha = self.read()
        identity = (receipt["post_id"], receipt["question_id"], receipt["forecast_at"])
        for existing in document["forecasts"]:
            normalized = {**existing, "forecast_at": canonical_time(existing["forecast_at"])}
            if (existing["post_id"], existing["question_id"], normalized["forecast_at"]) == identity:
                if normalized != receipt:
                    raise ProvenanceStoreUnavailable("conflicting_identity")
                return {"status": "already_recorded"}
        if len(document["forecasts"]) >= MAX_ENTRIES:
            raise ProvenanceStoreUnavailable("ledger_full")
        document["forecasts"].append(receipt)
        raw = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ProvenanceStoreUnavailable("ledger_full")
        acknowledgment = self._request("PUT", {
            "branch": BRANCH, "sha": previous_sha,
            "message": "Record verified automatic forecast provenance",
            "content": base64.b64encode(raw).decode("ascii"),
        })
        content = acknowledgment.get("content") if isinstance(acknowledgment, dict) else None
        if (not isinstance(content, dict) or content.get("path") != PATH
                or content.get("sha") != _blob_sha(raw)):
            raise ProvenanceStoreUnavailable("write_acknowledgment_unavailable")
        return {"status": "recorded"}


def read_runtime_provenance(*, environ=None, opener=None):
    """Review-only helper: one fixed GET, with explicit unknown on any failure."""
    try:
        document, _ = ProvenanceStore(environ=environ, opener=opener).read()
        return parse_manifest(document)
    except ProvenanceStoreUnavailable as error:
        return ProvenanceIndex(status="invalid" if str(error) == "invalid_ledger" else "unavailable",
                               source_name="runtime_ledger")
    except (ValueError, TypeError, RecursionError):
        return ProvenanceIndex(status="invalid", source_name="runtime_ledger")


def enable_automatic_provenance(bot, *, model_id, bot_version, environ=None):
    """Called only after the automatic forecast configuration has been checked."""
    environ = os.environ if environ is None else environ
    bot._fresh_forecast_provenance = None
    bot._forecast_provenance_context = None
    if (environ.get("GITHUB_ACTIONS") != "true"
            or environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or environ.get("GITHUB_REF") != "refs/heads/main"
            or environ.get("GITHUB_RUN_ATTEMPT") != "1"
            or environ.get("GITHUB_WORKFLOW_REF") != WORKFLOW_REF):
        return False
    try:
        run_id = environ.get("GITHUB_RUN_ID", "")
        if not isinstance(run_id, str) or re.fullmatch(r"[1-9][0-9]{0,18}", run_id) is None:
            return False
        context = {"source_run_id": int(run_id), "source_commit_sha": environ.get("GITHUB_SHA"),
                   "model_id": model_id, "bot_version": bot_version}
        parse_manifest({"schema_version": 1, "repository": REPOSITORY, "evidence_basis": BASIS,
                        "forecasts": [{**context, "post_id": 1, "question_id": 1,
                                       "forecast_at": "2000-01-01T00:00:00Z"}]})
    except (ValueError, TypeError):
        return False
    bot._forecast_provenance_context = context
    return True


def remember_fresh_report(bot, report):
    """Keep an object-identity marker only on the newly generated report path.

    Restored journal reports are different objects and cannot consume it. A
    losing prepare race likewise returns a restored object. No journal fields
    change; the bounded marker holds the object itself to prevent id reuse.
    """
    context = getattr(bot, "_forecast_provenance_context", None)
    if context is not None and getattr(bot, "_fresh_forecast_provenance", None) is None:
        bot._fresh_forecast_provenance = (report, dict(context), datetime.now(timezone.utc))


def record_automatic_provenance(bot, report, evidence, *, environ=None, opener=None):
    """Consume fresh evidence once; receipt failures never affect publication."""
    marker = getattr(bot, "_fresh_forecast_provenance", None)
    bot._fresh_forecast_provenance = None
    if marker is None or marker[0] is not report:
        return {"status": "skipped", "reason": "no_fresh_generation_evidence"}
    try:
        question = report.question
        if (not isinstance(evidence, dict) or evidence.get("own_forecast_count") != 1
                or type(evidence.get("own_forecast_count")) is not int
                or type(evidence.get("post_id")) is not int
                or type(evidence.get("question_id")) is not int
                or evidence.get("post_id") != question.id_of_post
                or evidence.get("question_id") != question.id_of_question):
            return {"status": "skipped", "reason": "readback_identity_unavailable"}
        stamp = canonical_time(evidence.get("forecast_at"))
        published = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if not marker[2] <= published <= datetime.now(timezone.utc) + timedelta(seconds=5):
            return {"status": "skipped", "reason": "readback_time_outside_fresh_generation"}
        receipt = {**marker[1], "post_id": question.id_of_post,
                   "question_id": question.id_of_question, "forecast_at": stamp}
        return ProvenanceStore(environ=environ, opener=opener).append(receipt)
    except ProvenanceStoreUnavailable as error:
        return {"status": "skipped", "reason": str(error)}
    except Exception:
        # Optional telemetry must neither fail a completed forecast nor print
        # raw provider objects, credentials, or reports in error messages.
        return {"status": "skipped", "reason": "provenance_unavailable"}
