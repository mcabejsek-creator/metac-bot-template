"""Offline regression tests for provider cooldowns across production runs."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest

from tools.inventory_provider_holds import active_provider_hold


NOW = datetime(2026, 12, 16, 22, tzinfo=timezone.utc)
REPO = "owner/bot"
WORKFLOW_ID = 17
PATH = ".github/workflows/run_bot_automatic.yaml"
INDEX = "vrchcab-inventory-provider-hold-v1"


class EvidenceError(RuntimeError):
    pass


class FakeGitHub:
    """Serve GitHub-shaped evidence, rejecting any unexpected API path."""

    def __init__(self):
        self.pages = {}
        self.reads = []

    def _request(self, suffix):
        self.reads.append(suffix)
        return deepcopy(self.pages[suffix])

    def index_page(self, rows, *, total=None, page=1):
        self.pages[f"/actions/artifacts?name={INDEX}&per_page=100&page={page}"] = {
            "total_count": len(rows) if total is None else total, "artifacts": rows,
        }

    def source(self, run_id, deadline):
        origin = {"id": run_id, "head_branch": "main", "head_sha": "a" * 40,
                  "repository_id": 25, "head_repository_id": 25}
        issuance = (NOW - timedelta(days=1)).isoformat()
        run = {"id": run_id, "workflow_id": WORKFLOW_ID, "path": PATH,
               "head_branch": "main", "head_sha": origin["head_sha"], "event": "schedule",
               "run_attempt": 1, "conclusion": "failure", "status": "completed",
               "repository": {"id": 25, "full_name": REPO},
               "head_repository": {"id": 25, "full_name": REPO}, "created_at": issuance,
               "updated_at": issuance}
        index = {"id": 2 * run_id, "name": INDEX, "expired": False, "size_in_bytes": 110,
                 "workflow_run": deepcopy(origin), "created_at": issuance}
        receipt = dict(deepcopy(index), id=2 * run_id + 1,
                       name=f"vrchcab-inventory-cooldown-v1-{run_id}-1-{deadline}")
        self.pages[f"/actions/runs/{run_id}/attempts/1"] = run
        self.pages[f"/actions/runs/{run_id}/artifacts?per_page=2"] = {
            "total_count": 2, "artifacts": [receipt, deepcopy(index)],
        }
        return index, run, receipt


def check(api):
    return active_provider_hold(api, now=NOW, repository=REPO, workflow_id=WORKFLOW_ID,
                                workflow_path=PATH, error=EvidenceError)


class ProviderHoldTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.epoch = int(NOW.timestamp())

    def test_empty_index_costs_one_get(self):
        self.api.index_page([])
        self.assertIsNone(check(self.api))
        self.assertEqual(len(self.api.reads), 1)

    def test_newer_elapsed_receipt_does_not_clear_older_longer_hold(self):
        older, _, _ = self.api.source(61, self.epoch + 9000)
        newer, _, _ = self.api.source(75, self.epoch - 1)
        self.api.index_page([newer, older])
        self.assertEqual(check(self.api), self.epoch + 9000)

    def test_deadline_is_clear_at_exact_second(self):
        index, _, _ = self.api.source(4, self.epoch)
        self.api.index_page([index])
        self.assertIsNone(check(self.api))

    def test_consistent_foreign_origins_and_workflows_cannot_impose_hold(self):
        fork, frun, _ = self.api.source(31, self.epoch + 3600)
        fork["workflow_run"]["head_repository_id"] = 99
        frun["head_repository"] = {"id": 99, "full_name": "other/bot"}
        other, orun, _ = self.api.source(32, self.epoch + 3600)
        orun.update(workflow_id=6, path=".github/workflows/other.yaml")
        self.api.index_page([fork, other])
        self.assertIsNone(check(self.api))

    def test_malformed_partial_and_duplicate_indexes_block(self):
        index, _, _ = self.api.source(61, self.epoch + 3600)
        for rows, total in (([], 1), ([index, index], 2), ([index], 201),
                            ([dict(index, expired=None)], 1), ([dict(index, id=0)], 1),
                            ([index], True)):
            with self.subTest(total=total, count=len(rows)):
                self.api.index_page(rows, total=total)
                with self.assertRaises(EvidenceError):
                    check(self.api)

    def test_partial_run_scope_or_mismatched_cooldown_receipt_blocks(self):
        for changes in ({"expired": True}, {"name": "unrelated"},
                        {"name": f"vrchcab-inventory-cooldown-v1-61-2-{self.epoch}"},
                        {"workflow_run": {}}, {"size_in_bytes": 0}):
            with self.subTest(changes=changes):
                index, _, receipt = self.api.source(61, self.epoch + 3600)
                receipt.update(changes)
                self.api.index_page([index])
                with self.assertRaises(EvidenceError):
                    check(self.api)
        index, _, _ = self.api.source(61, self.epoch + 3600)
        self.api.index_page([index])
        self.api.pages["/actions/runs/61/artifacts?per_page=2"]["artifacts"].pop()
        with self.assertRaises(EvidenceError):
            check(self.api)

    def test_contradictory_first_attempt_source_blocks(self):
        for changes in ({"id": 999}, {"run_attempt": 2}, {"head_sha": "b" * 40},
                        {"path": ".github/workflows/other.yaml"}, {"head_branch": "other"}):
            with self.subTest(changes=changes):
                index, run, _ = self.api.source(61, self.epoch + 3600)
                run.update(changes)
                self.api.index_page([index])
                with self.assertRaises(EvidenceError):
                    check(self.api)

    def test_index_changed_while_clearing_an_elapsed_hold_blocks(self):
        class ChangingIndex(FakeGitHub):
            def _request(self, suffix):
                page = super()._request(suffix)
                if suffix.startswith("/actions/artifacts?") and self.reads.count(suffix) == 2:
                    page["artifacts"] = []
                    page["total_count"] = 0
                return page

        api = ChangingIndex()
        index, _, _ = api.source(86, self.epoch)
        api.index_page([index])
        with self.assertRaises(EvidenceError):
            check(api)

    def test_expired_index_rows_allow_second_page_with_one_live_run(self):
        expired = []
        for run_id in range(1, 101):
            row, _, _ = self.api.source(run_id, self.epoch)
            expired.append(dict(row, expired=True))
        live, _, _ = self.api.source(101, self.epoch + 1500)
        self.api.index_page(expired, total=101)
        self.api.index_page([live], total=101, page=2)
        self.assertEqual(check(self.api), self.epoch + 1500)
        self.assertEqual([p for p in self.api.reads if "/attempts/" in p],
                         ["/actions/runs/101/attempts/1"])

    def test_over_live_bound_fails_instead_of_truncating(self):
        markers = [self.api.source(run_id, self.epoch)[0] for run_id in range(1, 34)]
        self.api.index_page(markers)
        with self.assertRaises(EvidenceError):
            check(self.api)
        self.assertLessEqual(sum("/attempts/" in path for path in self.api.reads), 32)
