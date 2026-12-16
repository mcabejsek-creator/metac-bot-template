"""Read GitHub's immutable receipts for provider cooldowns across production runs."""

from datetime import datetime
import re


INDEX = "vrchcab-inventory-provider-hold-v1"
PAGE_SIZE = 100
MAX_PAGES = 2
MAX_LIVE_SOURCES = 32


def _positive(value):
    return type(value) is int and value > 0


def _page(result, error):
    if not isinstance(result, dict):
        raise error("Invalid provider hold response")
    total, rows = result.get("total_count"), result.get("artifacts")
    if type(total) is not int or total < 0 or not isinstance(rows, list):
        raise error("Invalid provider hold inventory")
    return total, rows


def _origin(item, error):
    source = item.get("workflow_run")
    if (not isinstance(source, dict)
            or not all(_positive(source.get(k)) for k in ("id", "repository_id", "head_repository_id"))
            or not isinstance(source.get("head_branch"), str) or not source["head_branch"]
            or not isinstance(source.get("head_sha"), str)
            or not re.fullmatch(r"[a-f0-9]{40}", source["head_sha"])):
        raise error("Invalid provider hold artifact origin")
    return source


def _artifact_origin(item, error, *, allow_expired=False):
    if (not isinstance(item, dict) or not _positive(item.get("id"))
            or not isinstance(item.get("name"), str) or type(item.get("expired")) is not bool
            or (item["expired"] and not allow_expired) or not _positive(item.get("size_in_bytes"))):
        raise error("Invalid or expired provider hold artifact")
    return _origin(item, error)


def _matches_origin(source, origin, error):
    for key in ("repository", "head_repository"):
        repo = source.get(key)
        if (not isinstance(repo, dict) or not _positive(repo.get("id"))
                or repo["id"] != origin[key + "_id"]):
            raise error("Provider hold repository identity differs")
    if (not _positive(source.get("id")) or source["id"] != origin["id"]
            or source.get("head_sha") != origin["head_sha"]
            or source.get("head_branch") != origin["head_branch"]):
        raise error("Provider hold run identity differs")


def retry_epoch(source, scoped_page, *, index_id=None, expect_index=False, error):
    """Get the verified deadline from the source run's own first-attempt receipt."""
    total, rows = _page(scoped_page, error)
    # The source's exact immutable deadline outlives its short-lived lookup
    # index. A global lookup must bind both records to the listed index ID.
    minimum = 2 if index_id is not None else 1
    maximum = 2 if expect_index else 1
    if (total != len(rows) or not minimum <= total <= maximum
            or not _positive(source.get("id")) or type(source.get("run_attempt")) is not int
            or source["run_attempt"] != 1
            or source.get("head_branch") != "main"):
        raise error("Incomplete source-scoped inventory cooldown evidence")
    ids = set()
    fixed_id, epoch = None, None
    pattern = rf"vrchcab-inventory-cooldown-v1-{source['id']}-1-([0-9]{{10}})"
    for item in rows:
        is_index = isinstance(item, dict) and item.get("name") == INDEX
        origin = _artifact_origin(item, error, allow_expired=is_index and index_id is None and expect_index)
        _matches_origin(source, origin, error)
        if origin["repository_id"] != origin["head_repository_id"] or item["id"] in ids:
            raise error("Conflicting provider hold artifact identity")
        ids.add(item["id"])
        if item["name"] == INDEX and expect_index and fixed_id is None:
            fixed_id = item["id"]
            continue
        match = re.fullmatch(pattern, item["name"])
        if match is None or epoch is not None:
            raise error("Unexpected or duplicate provider hold receipt")
        epoch = int(match.group(1))
    if epoch is None or (index_id is not None and fixed_id != index_id):
        raise error("Provider hold index and receipt disagree")
    try:
        started = datetime.fromisoformat(source["created_at"].replace("Z", "+00:00"))
        if started.utcoffset() is None or epoch < started.timestamp():
            raise ValueError()
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        raise error("Provider hold deadline or source timestamp is invalid") from None
    return epoch


def _snapshot(api, error):
    entries = {}
    total = None
    for page in range(1, MAX_PAGES + 1):
        response = api._request(f"/actions/artifacts?name={INDEX}&per_page={PAGE_SIZE}&page={page}")
        count, rows = _page(response, error)
        if total is None:
            total = count
        if (count != total or total > MAX_PAGES * PAGE_SIZE
                or len(rows) != min(PAGE_SIZE, total - len(entries))):
            raise error("Incomplete repository provider hold inventory")
        for item in rows:
            if (not isinstance(item, dict) or not _positive(item.get("id"))
                    or item["id"] in entries or item.get("name") != INDEX
                    or type(item.get("expired")) is not bool):
                raise error("Invalid or duplicate provider hold index")
            if not item["expired"]:
                _artifact_origin(item, error)
            entries[item["id"]] = item
        if len(entries) == total:
            return entries
    raise error("Repository provider hold inventory exceeds bound")


def _production_source(source, origin, repository, workflow_id, workflow_path, error):
    if not isinstance(source, dict):
        raise error("Invalid provider hold source run")
    _matches_origin(source, origin, error)
    if (type(source.get("run_attempt")) is not int or source["run_attempt"] != 1
            or source["repository"].get("full_name") != repository
            or not isinstance(source["head_repository"].get("full_name"), str)
            or not source["head_repository"]["full_name"]
            or not _positive(source.get("workflow_id"))
            or not isinstance(source.get("path"), str) or not source["path"]
            or not isinstance(source.get("event"), str) or not source["event"]):
        raise error("Invalid first-attempt provider hold source")
    same_repo = source["head_repository"]["full_name"] == repository
    same_workflow = source["workflow_id"] == workflow_id
    if (same_repo != (origin["repository_id"] == origin["head_repository_id"])
            or same_workflow != (source["path"] == workflow_path)):
        raise error("Conflicting provider hold source provenance")
    if (not same_workflow or not same_repo or origin["head_branch"] != "main"
            or source["event"] in {"pull_request", "pull_request_target"}):
        return False
    if (source["event"] not in {"push", "schedule", "workflow_dispatch"}
            or source.get("status") != "completed" or source.get("conclusion") != "failure"):
        raise error("Unconfirmed production provider hold")
    return True


def active_provider_hold(api, *, now, repository, workflow_id, workflow_path, error):
    """Return an active trusted deadline. Only a complete, stable scan can clear a hold."""
    entries = _snapshot(api, error)
    # GitHub supplies the artifact's immutable origin. Fork and non-main
    # artifacts cannot be issued by the publishing workflow on its own main.
    candidates = []
    for item in entries.values():
        if item["expired"]:
            continue
        origin = item["workflow_run"]
        if origin["head_branch"] == "main" and origin["head_repository_id"] == origin["repository_id"]:
            candidates.append(item)
    for number, item in enumerate(candidates, start=1):
        if number > MAX_LIVE_SOURCES:
            raise error("Live provider hold index exceeds the verification bound; awaiting index expiry")
        origin = item["workflow_run"]
        run_id = origin["id"]
        source = api._request(f"/actions/runs/{run_id}/attempts/1")
        if not _production_source(source, origin, repository, workflow_id, workflow_path, error):
            continue
        scoped = api._request(f"/actions/runs/{run_id}/artifacts?per_page=2")
        epoch = retry_epoch(source, scoped, index_id=item["id"], expect_index=True, error=error)
        if epoch > now.timestamp():
            return epoch
    if (candidates or len(entries) > PAGE_SIZE) and entries != _snapshot(api, error):
        raise error("Repository provider hold inventory changed during verification")
    return None
