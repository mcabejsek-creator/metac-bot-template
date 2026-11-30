"""Exact forecast identity and provenance coverage; entirely offline."""

from datetime import timedelta
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import forecast_provenance as provenance
import resolved_forecast_review as review
if __package__:
    from .test_resolved_forecast_review import BASE, NOW, forecast, post
else:  # The read-only daily workflow deliberately has no SDK dependencies.
    from test_resolved_forecast_review import BASE, NOW, forecast, post


def entry(identifier=1, *, start=BASE, sha="a" * 40, version="vrchcab-gpt41-v2", run_id=10):
    return {"post_id": identifier + 1000, "question_id": identifier,
            "forecast_at": review._iso(start), "source_run_id": run_id,
            "source_commit_sha": sha, "model_id": "openrouter/openai/gpt-4.1", "bot_version": version}


def manifest(entries=None, *, basis="reviewed_own_history_and_original_run"):
    return {"schema_version": 1, "repository": provenance.REPOSITORY,
            "evidence_basis": basis, "forecasts": [entry()] if entries is None else entries}


class ManifestTests(unittest.TestCase):
    def test_exact_timestamp_is_normalized_not_rounded_or_inferred(self):
        item = entry()
        item["forecast_at"] = "2026-08-01T02:00:00+02:00"
        index = provenance.parse_manifest(manifest([item]))
        row = review.extract_records([post()], now=NOW)[0][0]
        self.assertEqual(index.match(row)["status"], "matched_exact_evidence")
        row["forecast_at"] = review._iso(BASE + timedelta(microseconds=1))
        self.assertEqual(index.match(row)["status"], "unknown")

    def test_same_timestamp_requires_exact_post_and_question(self):
        index = provenance.parse_manifest(manifest())
        row = review.extract_records([post()], now=NOW)[0][0]
        for field in ("post_id", "question_id"):
            changed = dict(row)
            changed[field] += 1
            self.assertEqual(index.match(changed)["reason"], "no_exact_production_evidence")

    def test_invalid_identifiers_timestamps_and_output_strings_rejected(self):
        for field, value in (("post_id", True), ("question_id", 0), ("source_run_id", "10"),
                             ("source_commit_sha", "main"), ("forecast_at", "2026-08-01"),
                             ("model_id", "model|injected"), ("bot_version", "label\ntext"),
                             ("source_job_id", -1)):
            with self.subTest(field=field):
                item = entry()
                item[field] = value
                with self.assertRaises(ValueError):
                    provenance.parse_manifest(manifest([item]))
        for field, value in (("repository", "other/repo"), ("evidence_basis", "estimated_from_date"),
                             ("schema_version", True)):
            data = manifest()
            data[field] = value
            with self.assertRaises(ValueError):
                provenance.parse_manifest(data)

    def test_duplicate_identities_rejected_instead_of_last_wins(self):
        changed = entry(sha="b" * 40)
        with self.assertRaises(ValueError):
            provenance.parse_manifest(manifest([entry(), changed]))

    def test_conflicting_sources_remain_unknown_but_unrelated_matches_survive(self):
        historical = provenance.parse_manifest(manifest([entry(), entry(2)]))
        runtime = provenance.parse_manifest(manifest([entry(sha="b" * 40)],
                                                     basis="verified_fresh_production_readback"))
        joined = provenance.merge_indexes(historical, runtime)
        rows = review.extract_records([post(), post(2)], now=NOW)[0]
        self.assertEqual(joined.match(rows[0])["reason"], "conflicting_provenance_evidence")
        self.assertEqual(joined.match(rows[1])["status"], "matched_exact_evidence")
        self.assertEqual(len(joined.conflicts), 1)

    def test_unavailable_source_does_not_destroy_valid_reviewed_matches(self):
        joined = provenance.merge_indexes(provenance.parse_manifest(manifest()),
                                          provenance.ProvenanceIndex(status="unavailable", source_name="runtime_ledger"))
        row = review.extract_records([post()], now=NOW)[0][0]
        self.assertEqual(joined.match(row)["status"], "matched_exact_evidence")
        self.assertEqual(joined.source_statuses, [{"source": "reviewed_manifest", "status": "ready"},
                                                 {"source": "runtime_ledger", "status": "unavailable"}])

    def test_later_forensic_review_does_not_remove_a_prospective_case(self):
        historical = provenance.parse_manifest(manifest())
        runtime = provenance.parse_manifest(manifest(basis="verified_fresh_production_readback"))
        row = review.extract_records([post()], now=NOW)[0][0]
        for indexes in ((historical, runtime), (runtime, historical)):
            joined = provenance.merge_indexes(*indexes)
            self.assertEqual(joined.match(row)["evidence_basis"], "verified_fresh_production_readback")

    def test_local_load_is_bounded_and_failure_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            self.assertEqual(provenance.load_manifest(path).status, "unavailable")
            path.write_text("not json")
            self.assertEqual(provenance.load_manifest(path).status, "invalid")
            path.write_text("[" * 2000 + "]" * 2000)
            self.assertEqual(provenance.load_manifest(path).status, "invalid")
            path.write_bytes(b" " * (provenance.MAX_MANIFEST_BYTES + 1))
            self.assertEqual(provenance.load_manifest(path).status, "invalid")
            path.write_text(json.dumps(manifest()))
            self.assertEqual(provenance.load_manifest(path).status, "ready")
        with self.assertRaises(ValueError):
            provenance.parse_manifest(manifest([entry()] * (provenance.MAX_ENTRIES + 1)))


class ReportProvenanceTests(unittest.TestCase):
    def test_post_boundary_forecast_can_still_be_old_version_and_unknown_is_explicit(self):
        start = review.VERSION_BOUNDARY + timedelta(hours=1)
        data = [post(1, start=start), post(2, start=start + timedelta(hours=4))]
        index = provenance.parse_manifest(manifest([entry(start=start)]))
        report = review.build_report(data, now=NOW, provenance=index)
        self.assertEqual(report["summary"]["cohorts"]["from_2026_11_10"]["resolved_forecasted_questions"], 2)
        actual = report["summary"]["code_provenance"]
        self.assertEqual(actual["matched_resolved_forecasts"], 1)
        self.assertEqual(actual["unknown_resolved_forecasts"], 1)
        self.assertEqual(actual["by_code_version"][0]["bot_version"], "vrchcab-gpt41-v2")
        self.assertFalse(actual["date_inference_used"])
        self.assertFalse(actual["causal_model_comparison"])
        self.assertIn("Unknown", review.markdown_summary(report["summary"]))

    def test_selected_spot_forecast_not_latest_gets_version(self):
        data = post()
        update = BASE + timedelta(hours=1, minutes=30)
        data["question"]["my_forecasts"]["history"][0]["end_time"] = update.timestamp()
        data["question"]["my_forecasts"]["history"].append(forecast(update, .1))
        index = provenance.parse_manifest(manifest([entry(), entry(start=update, sha="b" * 40,
                                                                  version="vrchcab-gpt41-v3", run_id=11)]))
        report = review.build_report([data], now=NOW, provenance=index)
        groups = report["summary"]["code_provenance"]["by_code_version"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["source_commit_sha"], "a" * 40)
        self.assertEqual(set(groups[0]["official_scores"]), {"spot_peer_score", "spot_baseline_score"})
        self.assertNotIn("peer_score", groups[0]["official_scores"])

    def test_fallback_without_unique_spot_forecast_is_not_attributed(self):
        data = post()
        data["question"]["spot_scoring_time"] = None
        report = review.build_report([data], now=NOW, provenance=provenance.parse_manifest(manifest()))
        self.assertEqual(report["resolved_records"][0]["provenance"]["reason"], "no_unique_spot_forecast")
        self.assertEqual(report["summary"]["code_provenance"]["by_code_version"], [])

    def test_shared_label_does_not_collapse_different_commits(self):
        entries = [entry(1, version="vrchcab-gpt41-v3"),
                   entry(2, sha="b" * 40, version="vrchcab-gpt41-v3")]
        report = review.build_report([post(1), post(2)], now=NOW,
                                     provenance=provenance.parse_manifest(manifest(entries)))
        self.assertEqual(len(report["summary"]["code_provenance"]["by_code_version"]), 2)

    def test_forensic_selection_is_not_mixed_with_prospective_evidence(self):
        reviewed = provenance.parse_manifest(manifest([entry(1)]))
        runtime = provenance.parse_manifest(manifest([entry(2)], basis="verified_fresh_production_readback"))
        report = review.build_report([post(1), post(2)], now=NOW,
                                     provenance=provenance.merge_indexes(reviewed, runtime))
        summary = report["summary"]["code_provenance"]
        self.assertEqual(len(summary["by_code_version"]), 2)
        self.assertEqual(summary["matched_by_evidence_basis"],
                         {"reviewed_own_history_and_original_run": 1, "verified_fresh_production_readback": 1})
        rendered = review.markdown_summary(report["summary"])
        self.assertIn("Selected forensic cases", rendered)
        self.assertIn("Prospective fresh forecasts", rendered)
        self.assertIn("not representative model samples", rendered)

    def test_private_or_unrecognized_manifest_fields_never_exported(self):
        item = entry()
        item["research"] = "PRIVATE RESEARCH"
        item["token"] = "SECRET TOKEN"
        report = review.build_report([post()], now=NOW,
                                     provenance=provenance.parse_manifest(manifest([item])))
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertNotIn("SECRET", json.dumps(report))


class ReviewCliTests(unittest.TestCase):
    def run_review(self, *, runtime):
        class Reader:
            get_attempts = 3
            def __init__(self, token): pass
            def read(self): return [post()], True

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            evidence_path = base / "provenance.json"
            evidence_path.write_text(json.dumps(manifest()))
            output, summary = base / "review.json", base / "review.md"
            args = ["resolved_forecast_review.py", "--output", str(output), "--summary", str(summary),
                    "--provenance", str(evidence_path)]
            if runtime:
                args.append("--runtime-provenance")
            unavailable = provenance.ProvenanceIndex(status="unavailable", source_name="runtime_ledger")
            with patch("sys.argv", args), patch.object(review, "ResolvedReviewReader", Reader), \
                    patch("forecast_provenance_store.read_runtime_provenance", return_value=unavailable) as read_runtime, \
                    redirect_stdout(io.StringIO()):
                review.main()
            return json.loads(output.read_text()), summary.read_text(), read_runtime.call_count

    def test_runtime_source_requires_explicit_flag(self):
        report, text, calls = self.run_review(runtime=False)
        self.assertEqual(calls, 0)
        self.assertEqual(report["summary"]["code_provenance"]["matched_resolved_forecasts"], 1)

    def test_unavailable_runtime_source_is_visible_and_does_not_fail_review(self):
        report, text, calls = self.run_review(runtime=True)
        self.assertEqual(calls, 1)
        self.assertEqual(report["summary"]["code_provenance"]["matched_resolved_forecasts"], 1)
        self.assertIn("runtime_ledger=unavailable", text)


if __name__ == "__main__":
    unittest.main()
