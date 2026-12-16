"""Use a trusted clock or production completion to back up the daily read-only review."""

from datetime import datetime, timedelta, timezone
import json
import os
import re

from tools.recover_automatic_startup import (
    ACTIVE, GitHubActions, RecoveryUnavailable, _context, _validate_run, _wake_event,
)

WORKFLOW = "review_bot.yaml"
PATH = ".github/workflows/" + WORKFLOW
ARTIFACT = "resolved-forecast-review"
MAX_RUNS = 8


class ReviewAPI(GitHubActions):
    def workflow(self):
        return self._request("/actions/workflows/" + WORKFLOW)

    def runs(self, day):
        return self._request(f"/actions/workflows/{WORKFLOW}/runs?branch=main&created={day}&per_page={MAX_RUNS}")

    def jobs(self, run_id):
        return self._request(f"/actions/runs/{run_id}/attempts/1/jobs?per_page=1")

    def artifacts(self, run_id):
        return self._request(f"/actions/runs/{run_id}/artifacts?name={ARTIFACT}&per_page=1")

    def dispatch(self):
        return self._request("/actions/workflows/" + WORKFLOW + "/dispatches", dispatch=True)


def _items(page, key, limit):
    if not isinstance(page, dict):
        raise RecoveryUnavailable("Missing daily review inventory: " + key)
    rows, total = page.get(key), page.get("total_count")
    if (not isinstance(rows, list) or type(total) is not int or total != len(rows)
            or total > limit or any(not isinstance(row, dict) for row in rows)):
        raise RecoveryUnavailable("Incomplete daily review inventory: " + key)
    return rows


def _saved_score(api, run):
    jobs = _items(api.jobs(run["id"]), "jobs", 1)
    if not jobs:
        return False
    job = jobs[0]
    if (job.get("name") != "review_job" or job.get("run_id") != run["id"] or job.get("run_attempt") != 1
            or job.get("head_sha") != run["head_sha"] or job.get("status") != "completed"
            or not isinstance(job.get("steps"), list)):
        raise RecoveryUnavailable("Daily review job identity unavailable")
    for name in ("Review forecasts", "Confirm complete score inventory", "Keep the review"):
        matching = [step for step in job["steps"] if isinstance(step, dict) and step.get("name") == name]
        if (len(matching) != 1 or matching[0].get("status") != "completed"
                or matching[0].get("conclusion") != "success"):
            return False
    artifacts = _items(api.artifacts(run["id"]), "artifacts", 1)
    if not artifacts:
        return False
    artifact = artifacts[0]
    origin = artifact.get("workflow_run")
    if (artifact.get("name") != ARTIFACT or not isinstance(origin, dict)
            or origin.get("id") != run["id"] or origin.get("head_sha") != run["head_sha"]
            or origin.get("head_branch") != "main"):
        raise RecoveryUnavailable("Daily review artifact identity unavailable")
    return (artifact.get("expired") is False and type(artifact.get("size_in_bytes")) is int
            and artifact["size_in_bytes"] > 0)


def ensure_daily_review(env, *, now=None, api=None, event=None):
    # The job accepts no inputs, URLs, refs or artifacts from the waking run.
    _context(env, ("workflow_run",))
    _wake_event(env, event, for_daily_review=True)
    clock = (lambda: datetime.now(timezone.utc)) if now is None else (lambda: now)
    now = clock()
    if now.hour < 9:  # Give the native 07:43 UTC schedule time to finish.
        return "before_daily_fallback_window"
    api = api or ReviewAPI(env.get("GITHUB_TOKEN", ""))
    wf = api.workflow()
    if (wf.get("path") != PATH or type(wf.get("id")) is not int or wf["id"] <= 0
            or not isinstance(wf.get("state"), str)):
        raise RecoveryUnavailable("Daily review workflow identity unavailable")
    if wf["state"] != "active":
        return "daily_review_disabled"
    today = now.date()
    runs = _items(api.runs(today.isoformat()), "workflow_runs", MAX_RUNS)
    ids = set()
    active = recent = fallback_attempted = False
    for run in runs:
        started, updated = _validate_run(run, wf["id"], path=PATH)
        if (run["id"] in ids or started.date() != today or updated < started
                or updated > now + timedelta(seconds=30) or not isinstance(run.get("head_sha"), str)
                or not re.fullmatch(r"[a-f0-9]{40}", run["head_sha"])):
            raise RecoveryUnavailable("Invalid daily review run evidence")
        ids.add(run["id"])
        active |= run["status"] in ACTIVE
        recent |= now - updated < timedelta(minutes=10)
        actor = run.get("actor")
        if run["event"] == "workflow_dispatch":
            if not isinstance(actor, dict) or not isinstance(actor.get("login"), str):
                raise RecoveryUnavailable("Daily review dispatcher identity unavailable")
            fallback_attempted |= actor["login"] == "github-actions[bot]"
    if active or recent:
        return "daily_review_active_or_recent"
    for run in runs:
        if (run["run_attempt"] == 1 and run.get("conclusion") in {"success", "failure"}
                and _saved_score(api, run)):
            return "daily_score_already_saved"
    if fallback_attempted:
        raise RecoveryUnavailable("Today's fallback already ran without a confirmed score")
    # A native or manual review can start while job and artifact evidence is
    # being read. A changed snapshot always defers to the next independent wake.
    final_runs = _items(api.runs(today.isoformat()), "workflow_runs", MAX_RUNS)
    if final_runs != runs or clock().date() != today:
        return "daily_review_inventory_changed"
    latest = api.workflow()
    if any(latest.get(key) != wf[key] for key in ("id", "path", "state")):
        return "daily_review_workflow_changed"
    api.dispatch()
    return "one_readonly_daily_review_requested"


if __name__ == "__main__":
    try:
        print("DAILY_REVIEW " + json.dumps({"status": ensure_daily_review(os.environ)}))
    except RecoveryUnavailable as exc:
        print("DAILY_REVIEW " + json.dumps({"status": "unavailable", "reason": str(exc)}))
        raise SystemExit(1)
