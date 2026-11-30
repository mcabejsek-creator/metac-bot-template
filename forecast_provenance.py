"""Bounded provenance evidence for resolved-forecast reviews.

The manifest is exact forecast evidence, not a date-to-version lookup. Entries
are either reviewed historical matches or passive fresh-production receipts.
This module performs no network access or publication.
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import re


REPOSITORY = "mcabejsek-creator/metac-bot-template"
MAX_MANIFEST_BYTES = 1_000_000
MAX_ENTRIES = 2_000
EVIDENCE_BASES = ("reviewed_own_history_and_original_run", "verified_fresh_production_readback")


def canonical_time(value):
    if not isinstance(value, str):
        raise ValueError("invalid_provenance_timestamp")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError()
        return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise ValueError("invalid_provenance_timestamp") from None


def _positive_id(value):
    return type(value) is int and 0 < value < 2 ** 63


def _text(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


class ProvenanceIndex:
    def __init__(self, records=None, *, status="not_supplied", conflicts=None, source_statuses=None,
                 source_name="unspecified"):
        self.records = records or {}
        self.status = status
        self.conflicts = set(conflicts or ())
        self.source_statuses = list(source_statuses or [{"source": source_name, "status": status}])

    def match(self, row):
        # A fallback latest forecast is useful for diagnostics, but cannot own
        # the official spot score when its active-at-spot identity is unknown.
        if row["forecast_basis"] != "official_spot_time":
            return {"status": "unknown", "reason": "no_unique_spot_forecast"}
        if self.status != "ready":
            return {"status": "unknown", "reason": "provenance_manifest_" + self.status}
        key = (row["post_id"], row["question_id"], canonical_time(row["forecast_at"]))
        if key in self.conflicts:
            return {"status": "unknown", "reason": "conflicting_provenance_evidence"}
        evidence = self.records.get(key)
        if evidence is None:
            return {"status": "unknown", "reason": "no_exact_production_evidence"}
        return {"status": "matched_exact_evidence", **evidence}


def parse_manifest(document):
    """Reject the entire manifest on malformed or conflicting evidence."""
    if (not isinstance(document, dict) or document.get("schema_version") != 1
            or type(document.get("schema_version")) is not int
            or document.get("repository") != REPOSITORY
            or document.get("evidence_basis") not in EVIDENCE_BASES
            or not isinstance(document.get("forecasts"), list)
            or len(document["forecasts"]) > MAX_ENTRIES):
        raise ValueError("invalid_provenance_manifest")
    records = {}
    for item in document["forecasts"]:
        if (not isinstance(item, dict)
                or any(not _positive_id(item.get(key)) for key in ("post_id", "question_id", "source_run_id"))
                or not _text(item.get("source_commit_sha"), r"[0-9a-f]{40}")
                or not _text(item.get("model_id"), r"[A-Za-z0-9][A-Za-z0-9_./:+-]{0,159}")
                or not _text(item.get("bot_version"), r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,95}")
                or ("source_job_id" in item and not _positive_id(item["source_job_id"]))):
            raise ValueError("invalid_provenance_entry")
        stamp = canonical_time(item.get("forecast_at"))
        key = (item["post_id"], item["question_id"], stamp)
        source_url = f"https://github.com/{REPOSITORY}/actions/runs/{item['source_run_id']}"
        if "source_job_id" in item:
            source_url += f"/job/{item['source_job_id']}"
        evidence = {name: item[name] for name in ("source_run_id", "source_commit_sha", "model_id", "bot_version")}
        evidence["source_url"] = source_url
        evidence["evidence_basis"] = document["evidence_basis"]
        if key in records:
            raise ValueError("duplicate_provenance_identity")
        records[key] = evidence
    source = ("reviewed_manifest" if document["evidence_basis"] == EVIDENCE_BASES[0] else "runtime_ledger")
    return ProvenanceIndex(records, status="ready", source_name=source)


def merge_indexes(*indexes):
    """Conflicting exact identities remain unknown; one source cannot win."""
    records, conflicts = {}, set()
    fields = ("source_run_id", "source_commit_sha", "model_id", "bot_version")
    for index in indexes:
        conflicts.update(index.conflicts)
        if index.status != "ready":
            continue
        for key, evidence in index.records.items():
            previous = records.get(key)
            if previous is not None and any(previous[name] != evidence[name] for name in fields):
                conflicts.add(key)
            elif previous is None or evidence["evidence_basis"] == "verified_fresh_production_readback":
                # An independently captured prospective receipt stays in the
                # prospective sample even if the case is later investigated.
                records[key] = dict(evidence)
    for key in conflicts:
        records.pop(key, None)
    return ProvenanceIndex(records, status="ready" if any(index.status == "ready" for index in indexes) else "unavailable",
                           conflicts=conflicts,
                           source_statuses=[status for index in indexes for status in index.source_statuses])


def load_manifest(path):
    """Failure keeps the outcome review available, with attribution unknown."""
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ValueError("provenance_manifest_too_large")
        return parse_manifest(json.loads(raw))
    except OSError:
        return ProvenanceIndex(status="unavailable", source_name="reviewed_manifest")
    except (ValueError, UnicodeError, TypeError, RecursionError):
        return ProvenanceIndex(status="invalid", source_name="reviewed_manifest")
