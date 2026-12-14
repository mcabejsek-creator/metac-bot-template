# Verified sponsored funding pause

## Problem and evidence

Production run [49302047065](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/49302047065)
on main `a071422e42b7cc55faef477c29fe04e2cb033945` failed at
2026-12-14 13:54:23 UTC with `Sponsored reserve reached; no models`.
Its live job log shows zero verified forecasts and no immediate successor.
The funded-key check had validated the donated key's identity and metadata,
then found `limit_remaining < 5.00`. The old exception did not expose the
validated remaining amount; that historical log does not prove a zero balance.

A known lack of approved funds should be an explicit paused state. Repeating
the same generic process failure obscures whether a new defect occurred.
Silencing all sponsored-credit errors would be unsafe: an unexpected key,
invalid response or network error is still a failure to verify funding.

## Automatic behavior

The credit guard still performs at most one authenticated, read-only GET to
`https://openrouter.ai/api/v1/key`. Both complete tournament inventories and
the first candidate selection still precede this GET; an empty inventory does
not cause a new funding request. Identity, BYOK, management-key, numeric and
credit-ceiling validation all run before the reserve comparison.

Only a completely validated balance below the unchanged USD 5.00 reserve raises
`SponsoredReserveReached`, a specific `SponsoredCreditUnavailable` subclass.
Only automatic tournament mode catches it. The supervised first-live path
continues to raise an error for insufficient funds.

The automatic path reports the pause and returns no forecasts before creating
the paid research client, consulting the publication journal, invoking any
model, or submitting a forecast/comment. It neither claims a question nor
marks an unanswered question as completed. There is no credential fallback,
provider change, recharge, reserve reduction, ledger reset or paid retry.

The existing no-candidate comment recovery path is unchanged. The new pause
branch applies when an eligible unanswered question exists and the funded-key
check cannot permit new paid work.

## Observable state

The production log contains a single machine-readable line with this schema:

```json
{
  "status": "funding_paused",
  "reason": "reserve_reached",
  "funding_source": "metaculus_sponsored_openrouter",
  "remaining_usd": "4.987654",
  "reserve_usd": "5.00",
  "verified_forecasts": 0
}
```

The prefix is `AUTOMATIC_RUN_STATUS `. The number above is a synthetic example,
not an observed live balance. Accounting is rendered from validated numeric
values without rounding a below-reserve balance up to USD 5.00. No bearer
token, masked key label, key suffix, provider body or exception text is copied
into this record.

Under GitHub Actions, the bot also writes:

```text
run_status=funding_paused
funding_status=paused
sponsored_remaining_usd=<validated decimal>
sponsored_reserve_usd=5.00
verified_forecasts=0
```

An Actions warning and step summary clearly say that forecasting is paused,
that no new forecast was published, and that a successful pause is not recovered
forecasting. A fixed `Sponsored funding paused` workflow step exposes this
state to the bounded Jobs API readers. The immediate successor path must not
run on the pause signal, and stale recovery must not treat a successful paused
run as permission to dispatch another pass. Daily health and external monitors
must keep funding availability distinct from the ability to start a workflow.

No persistent funding flag needs clearing. A later normal run reads the
sponsored account again. If approved sponsored funds have been replenished to
at least USD 5.00, that run proceeds through the existing research, publication
and verification checks. A successful GET alone is not evidence that a forecast
was published or that the independent scheduling problem has recovered.

## Validation and release

Focused offline regressions cover the exact reserve boundary, one-GET behavior,
sanitized status/output accounting, invalid metadata at a low balance, generic
network/identity failures, the supervised first-live guard, zero research/journal/
model/publication calls while paused, and a later normal funded run without
resetting anything. The usual workflow, successor, stale-recovery and health
regressions cover the cross-workflow pause marker.

The complete strict offline suite and independent Codex review must pass on
the exact final candidate before deployment. After deployment, inspect the live
production log and workflow steps: `funding_paused` is an operationally visible
waiting state, not evidence that the underlying funding shortage was solved.
