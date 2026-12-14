"""Synthetic GET-only tests for Metaculus-donated OpenRouter credit preflight."""

from contextlib import redirect_stdout
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile

from .support import OfflineTestCase
from sponsored_credit_guard import (
    MINIMUM_SPONSORED_RESERVE_USD,
    METACULUS_FUNDED_KEY_ENDPOINT,
    SponsoredCreditUnavailable,
    SponsoredReserveReached,
    record_sponsored_funding_pause,
    verify_sponsored_openrouter_credit,
)


FAKE_TOKEN = "sk-or-v1-" + ("a" * 64) + "9fc"


class FakeReply:
    status = 200

    def __init__(self, data):
        self.body = json.dumps({"data": data}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, *_):
        return self.body


class FakeOpener:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request.get_method(), request.full_url, timeout))
        return FakeReply(self.data)


def funded_data(**changes):
    values = {
        "label": "sk-or-v1-abc...9fc",
        "limit": 100.0,
        "limit_remaining": 34.29481,
        "byok_usage": 65.70519,
        "include_byok_in_limit": True,
        "is_management_key": False,
    }
    values.update(changes)
    return values


class SponsoredCreditGuardTests(OfflineTestCase):
    def test_confirmed_sponsored_usage_exactly_one_get_and_no_model(self):
        opener = FakeOpener(funded_data())
        data = verify_sponsored_openrouter_credit(
            FAKE_TOKEN, expected_suffix="9fc", opener=opener,
        )
        self.assertEqual(opener.calls, [("GET", METACULUS_FUNDED_KEY_ENDPOINT, 15)])
        self.assertEqual(data["remaining_usd"], "34.29481")
        self.assertEqual(data["sponsored_byok_usage_usd"], "65.70519")
        self.assertNotIn("9fc", repr(data))
        self.assertNotIn("sk-or-", repr(data))

    def test_missing_or_personal_key_fails_without_any_api_request(self):
        for key, suffix in (
            ("", "9fc"), ("sk-or-v1-xyz", "9fc"), (FAKE_TOKEN, ""),
            (FAKE_TOKEN, "fff"), (FAKE_TOKEN, "9fc\n"),
            ("sk-or-v1-" + ("b" * 64) + "fff", "9fc"),
        ):
            opener = FakeOpener(funded_data())
            with self.subTest(key_suffix=suffix), self.assertRaises(SponsoredCreditUnavailable) as caught:
                verify_sponsored_openrouter_credit(key, expected_suffix=suffix, opener=opener)
            self.assertNotIsInstance(caught.exception, SponsoredReserveReached)
            self.assertEqual(opener.calls, [])

    def test_bad_metadata_remains_a_hard_failure_after_one_get(self):
        variants = (
            {"limit_remaining": None},
            {"limit_remaining": -2},
            {"limit_remaining": float("nan")},
            {"limit_remaining": 101},
            {"limit": 10},
            {"include_byok_in_limit": False},
            {"is_management_key": True},
            {"byok_usage": None},
            {"label": "sk-or-v1-abc...fff"},
            {"label": "plain-text-secret"},
        )
        for invalid in variants:
            opener = FakeOpener(funded_data(**invalid))
            with self.subTest(invalid=tuple(invalid)), self.assertRaises(SponsoredCreditUnavailable) as caught:
                verify_sponsored_openrouter_credit(FAKE_TOKEN, expected_suffix="9fc", opener=opener)
            self.assertNotIsInstance(caught.exception, SponsoredReserveReached)
            self.assertEqual(len(opener.calls), 1)

    def test_low_balance_cannot_hide_unverified_identity_or_funding_metadata(self):
        for invalid in ({"label": "sk-or-v1-abc...fff"}, {"byok_usage": None},
                        {"include_byok_in_limit": False}, {"is_management_key": True},
                        {"limit": None}, {"limit": 0}):
            opener = FakeOpener(funded_data(limit_remaining=4.99, **invalid))
            with self.subTest(invalid=tuple(invalid)), self.assertRaises(SponsoredCreditUnavailable) as caught:
                verify_sponsored_openrouter_credit(FAKE_TOKEN, expected_suffix="9fc", opener=opener)
            self.assertNotIsInstance(caught.exception, SponsoredReserveReached)
            self.assertEqual(len(opener.calls), 1)

    def test_funding_reserve_boundary(self):
        self.assertEqual(str(MINIMUM_SPONSORED_RESERVE_USD), "5.00")
        at_limit = FakeOpener(funded_data(limit_remaining=5))
        self.assertEqual(verify_sponsored_openrouter_credit(
            FAKE_TOKEN, expected_suffix="9fc", opener=at_limit
        )["remaining_usd"], "5")
        below = FakeOpener(funded_data(limit_remaining=4.999))
        with self.assertRaises(SponsoredReserveReached) as caught:
            verify_sponsored_openrouter_credit(
                FAKE_TOKEN, expected_suffix="9fc", opener=below,
            )
        self.assertEqual(caught.exception.remaining_usd, Decimal("4.999"))
        self.assertEqual(len(below.calls), 1)

    def test_pause_reports_exact_validated_balance_and_zero_forecasts_without_identity(self):
        opener = FakeOpener(funded_data(limit_remaining=4.987654))
        with self.assertRaises(SponsoredReserveReached) as caught:
            verify_sponsored_openrouter_credit(FAKE_TOKEN, expected_suffix="9fc", opener=opener)
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            output, summary = Path(directory) / "outputs", Path(directory) / "summary"
            with redirect_stdout(stdout):
                result = record_sponsored_funding_pause(caught.exception, environ={
                    "GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(output),
                    "GITHUB_STEP_SUMMARY": str(summary),
                })
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(outputs["funding_status"], "paused")
            self.assertEqual(outputs["run_status"], "funding_paused")
            self.assertEqual(outputs["verified_forecasts"], "0")
            self.assertEqual(outputs["sponsored_remaining_usd"], "4.987654")
            self.assertEqual(outputs["sponsored_reserve_usd"], "5.00")
            rendered = stdout.getvalue() + summary.read_text() + output.read_text()
        self.assertEqual(result["status"], "funding_paused")
        self.assertEqual(result["reason"], "reserve_reached")
        self.assertEqual(result["verified_forecasts"], 0)
        self.assertIn("not recovered forecasting", rendered)
        self.assertNotIn(FAKE_TOKEN, rendered)
        self.assertNotIn("9fc", rendered)
        self.assertNotIn("sk-or-", rendered)
        status_line = next(line for line in stdout.getvalue().splitlines()
                           if line.startswith("AUTOMATIC_RUN_STATUS "))
        self.assertEqual(json.loads(status_line.removeprefix("AUTOMATIC_RUN_STATUS ")), result)
        self.assertEqual(len(opener.calls), 1, "Reporting must never query or retry the API")

    def test_non_numeric_or_non_low_accounting_cannot_be_reported_as_a_pause(self):
        for amount in ("sk-or-v1-secret", 4.99, Decimal("NaN"), Decimal("Infinity"),
                       Decimal("-1"), Decimal("5.00"), Decimal("6")):
            with self.subTest(amount_type=type(amount).__name__), self.assertRaises(SponsoredCreditUnavailable):
                SponsoredReserveReached(remaining_usd=amount)
        with redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaises(SponsoredCreditUnavailable):
                record_sponsored_funding_pause(SponsoredCreditUnavailable("identity unavailable"), environ={})
        self.assertEqual(stdout.getvalue(), "")

    def test_actions_pause_without_required_output_signal_is_a_failure(self):
        pause = SponsoredReserveReached(remaining_usd=Decimal("4.99"))
        with redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaises(SponsoredCreditUnavailable) as caught:
                record_sponsored_funding_pause(pause, environ={"GITHUB_ACTIONS": "true"})
        self.assertNotIsInstance(caught.exception, SponsoredReserveReached)
        self.assertEqual(stdout.getvalue(), "")

    def test_network_failure_does_not_retry(self):
        class BrokenOpener:
            calls = 0
            def open(self, *_args, **_kwargs):
                self.calls += 1
                raise OSError("blocked")
        opener = BrokenOpener()
        with self.assertRaises(SponsoredCreditUnavailable) as caught:
            verify_sponsored_openrouter_credit(
                FAKE_TOKEN, expected_suffix="9fc", opener=opener,
            )
        self.assertNotIsInstance(caught.exception, SponsoredReserveReached)
        self.assertEqual(opener.calls, 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
