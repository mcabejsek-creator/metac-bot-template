"""Decide whether this read-only review job should score under its own concurrency lock."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from tools.recover_automatic_startup import (
    GitHubActions, REPOSITORY, RecoveryUnavailable, _wake_event,
)

PATH = ".github/workflows/review_bot.yaml"
WORKFLOW_ID = 347996131
SCORE = "vrchcab-complete-score-"
ATTEMPT = "vrchcab-review-attempt-"
MARKER_LIMIT = 12


class ReviewReader(GitHubActions):
    def has_marker(self, name):
        page = self._request(f"/actions/artifacts?name={name}&per_page={MARKER_LIMIT}")
        rows, total = page.get("artifacts"), page.get("total_count")
        if (type(total) is not int or not isinstance(rows, list) or total != len(rows)
                or total > MARKER_LIMIT):
            raise RecoveryUnavailable("Incomplete daily marker inventory")
        for item in rows:
            if not isinstance(item, dict) or item.get("name") != name:
                raise RecoveryUnavailable("Invalid daily marker inventory")
            origin = item.get("workflow_run")
            if not isinstance(origin, dict) or type(origin.get("id")) is not int or origin["id"] <= 0:
                raise RecoveryUnavailable("Invalid daily marker origin")
            if (not isinstance(origin.get("head_branch"), str) or not origin["head_branch"]
                    or type(item.get("expired")) is not bool or type(item.get("size_in_bytes")) is not int
                    or item["size_in_bytes"] <= 0):
                raise RecoveryUnavailable("Invalid daily marker metadata")
            if origin["head_branch"] != "main" or item["expired"]:
                continue
            run = self._request(f"/actions/runs/{origin['id']}/attempts/1")
            if (run.get("id") != origin["id"] or not isinstance(origin.get("head_sha"), str)
                    or not re.fullmatch(r"[a-f0-9]{40}", origin["head_sha"])
                    or run.get("head_sha") != origin["head_sha"]):
                raise RecoveryUnavailable("Daily marker run identity differs")
            if (type(run.get("workflow_id")) is not int or run["workflow_id"] <= 0
                    or type(run.get("run_attempt")) is not int or run["run_attempt"] <= 0
                    or any(not isinstance(run.get(key), str) or not run[key]
                           for key in ("path", "head_branch", "event"))
                    or any(not isinstance(run.get(key), dict)
                           or not isinstance(run[key].get("full_name"), str) or not run[key]["full_name"]
                           for key in ("repository", "head_repository"))):
                raise RecoveryUnavailable("Incomplete daily marker run provenance")
            if (run["head_branch"] != origin["head_branch"]
                    or (run["workflow_id"] == WORKFLOW_ID) != (run["path"] == PATH)):
                raise RecoveryUnavailable("Conflicting daily marker run provenance")
            if (run["workflow_id"] == WORKFLOW_ID and run["path"] == PATH
                    and run["head_branch"] == "main" and run["run_attempt"] == 1
                    and run["repository"]["full_name"] == REPOSITORY
                    and run["head_repository"]["full_name"] == REPOSITORY
                    and run["event"] in {"schedule", "push", "workflow_dispatch", "workflow_run"}):
                return True
        return False


def plan(env, *, now=None, reader=None, event=None):
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REPOSITORY") != REPOSITORY
            or env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or env.get("GITHUB_WORKFLOW_REF") != f"{REPOSITORY}/{PATH}@refs/heads/main"
            or not re.fullmatch(r"[1-9][0-9]*", env.get("GITHUB_RUN_ID", ""))
            or not re.fullmatch(r"[a-f0-9]{40}", env.get("GITHUB_SHA", ""))):
        raise RecoveryUnavailable("Daily review requires its own first main-branch attempt")
    now = now or datetime.now(timezone.utc)
    day = now.date().isoformat()
    if env.get("GITHUB_EVENT_NAME") in {"push", "schedule", "workflow_dispatch"}:
        return "normal_review", day
    if env.get("GITHUB_EVENT_NAME") != "workflow_run":
        raise RecoveryUnavailable("Unexpected daily review event")
    _wake_event(env, event, for_daily_review=True)
    if now.hour < 9:
        return "before_daily_fallback_window", day
    reader = reader or ReviewReader(env.get("GITHUB_TOKEN", ""))
    if reader.has_marker(SCORE + day):
        return "daily_score_already_saved", day
    if reader.has_marker(ATTEMPT + day):
        return "daily_fallback_previously_attempted", day
    return "score_in_this_run", day


def main():
    try:
        status, day = plan(os.environ)
    except RecoveryUnavailable as exc:
        print("DAILY_REVIEW " + json.dumps({"status": "unavailable", "reason": str(exc)}))
        return 1
    print("DAILY_REVIEW " + json.dumps({"status": status, "date_utc": day}))
    if status == "daily_fallback_previously_attempted":
        print("::warning::An earlier fallback attempted today's score. Its completion is unconfirmed.")
    if status in {"normal_review", "score_in_this_run"}:
        Path("daily-review-marker.txt").write_text(day + " " + os.environ["GITHUB_RUN_ID"] + "\n")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"status={status}\nday={day}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
