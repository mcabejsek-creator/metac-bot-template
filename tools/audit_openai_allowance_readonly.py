"""Read only the existing bridge ledger; emit bounded, sanitized aggregates.

Exactly four GitHub Contents GET attempts at most, to the manifest and fixed
encrypted sidecar. No initialization, reservation, state write, model call,
Metaculus request, decrypted file, request identifier or prompt export.
"""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from github_publication import GitHubStateError, configured_store
from openai_bridge_budget import (
    BRIDGE_ID, ENDS_AT, GitHubBridgeStorage, STARTS_AT, TOTAL_BUDGET_USD,
    _parse_time, _stamp, _time_text, _validate_state,
)


REPOSITORY = "mcabejsek-creator/metac-bot-template"
STATE_BRANCH = "metaculus-publication-state"
STATE_PATH = "publication.enc"
STATE_SCOPE = "default-bot"
WORKFLOW = ".github/workflows/audit_openai_allowance_readonly.yaml"
APPROVAL = "YES_OPENAI_ALLOWANCE_GITHUB_GET_ONLY"
MAX_GITHUB_GETS = 4
FOCUS_POST_ID = 47095
MODE = "openai_lifetime_allowance_readonly_audit"
LIMITATIONS = (
    "reserved_usd is the historical sum of request bounds. accounted_usd includes "
    "uncached usage plus 20% for completed receipts and full unfinished reservations. "
    "Admission also protects the potential margin on unfinished requests. These "
    "application amounts do not establish billing or grant balance. An unfinished "
    "reservation does not establish whether "
    "a request reached the provider or was billed. A completed receipt does not "
    "prove Metaculus publication. No retry, reset or additional spending is authorized."
)


class GetOnlyBridgeSession:
    """Allow only the two fixed state URLs, one branch and four GET attempts."""

    def __init__(self, transport, contents):
        if (contents.repository, contents.branch, contents.path) != (
                REPOSITORY, STATE_BRANCH, STATE_PATH):
            raise GitHubStateError("Allowance audit refused an unexpected state scope")
        self.transport = transport
        self.calls = 0
        self.urls = frozenset({contents.url, contents.url + "." + BRIDGE_ID + ".enc"})

    def request(self, method, url, **kwargs):
        if (method != "GET" or not isinstance(url, str) or url not in self.urls
                or set(kwargs) != {"headers", "timeout", "allow_redirects", "params"}
                or kwargs["params"] != {"ref": STATE_BRANCH}
                or kwargs["allow_redirects"] is not False
                or kwargs["timeout"] != (10, 30)):
            raise GitHubStateError("Allowance audit refused an unsafe network request")
        if self.calls >= MAX_GITHUB_GETS:
            raise GitHubStateError("Allowance audit exhausted four GET attempts")
        self.calls += 1
        return self.transport.request(method, url, **kwargs)


def _counts(rows, *, allowance=None):
    completed = [row for row in rows if row["state"] == "complete"]
    unfinished = [row for row in rows if row["state"] == "reserved"]
    counts = {
        "requests": len(rows),
        "completed_requests": len(completed),
        "unfinished_requests": len(unfinished),
    }
    if allowance is not None:
        return {**counts, **allowance.summary()}
    return {
        **counts,
        "reserved_usd": format(sum((Decimal(row["reserved_usd"]) for row in rows), Decimal(0)), "f"),
        "completed_receipt_estimate_usd": format(sum((
            Decimal(row["usage"]["uncached_estimate_usd"]) for row in completed
        ), Decimal(0)), "f"),
    }


def audit_store(store, *, current=None):
    """Authenticate the registered sidecar twice without changing any state."""
    gate = GetOnlyBridgeSession(store.contents.session, store.contents)
    store.contents.session = gate
    storage = GitHubBridgeStorage(store)
    state, first_sha = storage.load()
    after, second_sha = storage.load()
    if first_sha != second_sha or state != after:
        raise GitHubStateError("Allowance audit refused a changing sidecar")
    now = _stamp(current if current is not None else datetime.now(timezone.utc))
    allowance, blocked = _validate_state(state, current=now)
    rows = list(state["requests"].values())
    focus = [row for row in rows if row["post_id"] == FOCUS_POST_ID]
    unfinished = [row for row in focus if row["state"] == "reserved"]
    return {
        "mode": MODE,
        "status": "audited",
        "checked_at_utc": _time_text(now),
        "bridge_id": BRIDGE_ID,
        "sidecar_unchanged_on_second_read": True,
        "registered_campaign_authenticated": True,
        "lifetime_reservation_limit_usd": str(TOTAL_BUDGET_USD),
        "expires_at_utc": _time_text(ENDS_AT),
        "campaign_started": now >= STARTS_AT,
        "campaign_expired": now >= ENDS_AT,
        **_counts(rows, allowance=allowance),
        "blocked_post_count": len(blocked),
        "focus_post": {
            "post_id": FOCUS_POST_ID,
            "seen_in_ledger": bool(focus),
            **_counts(focus),
            "blocked_by_unfinished_reservation": FOCUS_POST_ID in blocked,
            "unfinished_by_model": {
                model: sum(row["model"] == model for row in unfinished)
                for model in ("gpt-4.1", "gpt-4o-mini")
            },
            "latest_reserved_at_utc": max((row["reserved_at"] for row in focus), key=_parse_time, default=None),
            "latest_completed_at_utc": max((row["completed_at"] for row in focus
                                            if row["state"] == "complete"), key=_parse_time, default=None),
        },
        "github_get_attempts": gate.calls,
        "maximum_github_get_attempts": MAX_GITHUB_GETS,
        "github_write_requests": 0,
        "paid_model_calls": 0,
        "metaculus_requests": 0,
        "provider_balance_verified": False,
        "limitations": LIMITATIONS,
    }


def require_audit_environment(env):
    expected = {
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": REPOSITORY + "/" + WORKFLOW + "@refs/heads/main",
        "METACULUS_PUBLICATION_BACKEND": "github",
        "METACULUS_PUBLICATION_STATE_BRANCH": STATE_BRANCH,
        "METACULUS_PUBLICATION_STATE_PATH": STATE_PATH,
        "METACULUS_PUBLICATION_SCOPE": STATE_SCOPE,
        "VRCHCAB_APPROVE_OPENAI_ALLOWANCE_AUDIT": APPROVAL,
    }
    if (any(env.get(key) != value for key, value in expected.items())
            or not env.get("GITHUB_TOKEN") or not env.get("METACULUS_TOKEN")
            or env.get("VRCHCAB_OPENAI_BRIDGE_KEY") or env.get("OPENAI_API_KEY")):
        raise GitHubStateError("Allowance audit requires its approved main read-only workflow")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-readonly", action="store_true", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        require_audit_environment(os.environ)
        report = audit_store(configured_store())
    except Exception:
        # Never include exception text, response bodies, state or credentials.
        report = {"mode": MODE, "status": "failed_closed", "state_changed": False,
                  "provider_balance_verified": False,
                  "message": "Allowance evidence unavailable; no retry or state reset authorized."}
    serialized = json.dumps(report, sort_keys=True, indent=2) + "\n"
    if args.output is not None:
        args.output.write_text(serialized, encoding="utf-8")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("## OpenAI lifetime allowance audit (GET only)\n\n```json\n" + serialized + "```\n")
    print("OPENAI_ALLOWANCE_AUDIT " + json.dumps(report, sort_keys=True), flush=True)
    return 0 if report["status"] == "audited" else 1


if __name__ == "__main__":
    sys.exit(main())
