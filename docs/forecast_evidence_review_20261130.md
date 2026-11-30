# Forecast evidence and version attribution — 30 November 2026

## Findings that justify this change

The 29 November [read-only outcome report](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/46284448331)
contains 344 resolved forecasts. Its period beginning 10 November contains 63
forecasts and an official spot-peer sum of -1194.814439. Its 26 binary forecasts
have Brier score 0.30111538. These are **forecast-date cohorts**, not identified
code versions. Different question sets, small samples, and successive changes
make a causal model ranking unjustified.

Five cases were checked against their original production runs and the exact
own-history timestamps in `resolved-review.json`, artifact 15320085106. They are
stored in [forecast_provenance.json](forecast_provenance.json). This is a selected
forensic sample, with four poor outcomes and one correct outcome; it must not be
presented as representative version accuracy. Other historical cases remain
unknown until similarly supported. No version is guessed from a deployment date.

### The largest loss already has a targeted repair

[Post 46352 / question 46585](https://www.metaculus.com/questions/46352/) asked
whether one of three named auction houses would report a public painting sale
of at least USD100 million before 1 January 2027. The [original run](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/42929449439/job/130224225244)
used commit `138fa9ebc456fdae71c6cd6ad2e6a8cc1d6af6fd` and explicitly logged
**vrchcab-gpt41-v2**, not v3. All three estimates were 1%. The exact forecast
timestamp was 2026-11-11T00:14:49.330429Z; official spot-peer was -421.084710.

Its research and rationale asserted that major fall auctions had ended and no
qualifying future sale was announced. Sotheby's [official article dated
30 October](https://www.sothebys.com/en/articles/editorial-pricing-the-priceless-how-to-value-vincent-van-gogh?_amp=true)
already described Van Gogh's *Chataigniers en fleurs* and the 18 November auction,
with a press projected value of USD180 million. That contemporary announcement
contradicted the bot's absence claim. It did not guarantee the sale or its price.

[PR54](https://github.com/mcabejsek-creator/metac-bot-template/pull/54) explicitly
repaired this mechanism on 11 November at 21:36 UTC, introducing the v3 label.
The current search planner already seeks older announcements of future events;
fact-checking seeks counterexamples to claims of no planned event; synthesis
must not infer exhaustive calendar coverage from snippets. We therefore add no
second auction-specific prompt patch. Sotheby's [later result](https://www.sothebys.com/en/docs/pdf/190m-record-breaking-van-gogh-leads-historic-777m-night-at-sothebys.pdf)
is outcome evidence only. The precise complete Metaculus resolution criteria
were not independently retrieved in this review.

This single v2 loss is about 35% of the negative net spot-peer total for the
post-10-November period. That does not vindicate v3; it demonstrates why the
period cannot be interpreted as v3's score.

### A concrete remaining numeric reasoning error

For [post 46605 / question 46865](https://www.metaculus.com/questions/46605/), the
[original run](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/44008184823/job/133788515622)
used a current Korean egg consumer-price observation of 7243 won. One estimate
then argued that the final published price would almost certainly be a multiple
of 50 because individual prices change in increments of 50–500 won. Its own
7243 observation already contradicts that assumed grid.

The [official Dabom series](https://www.ekapepia.com/v3/price/livestock/egg/distrPrice.do?menuSn=36)
confirms 7243 on 16 November and later reports 6870 on 27 November. The latter
is outcome evidence, not a forecast-time input. It lies slightly below the
published P10 of 6910.872314. The incorrect grid claim is demonstrable; its
contribution to the -134.709475 spot-peer loss is not isolated.

The numeric prompt now distinguishes component tick sizes from the precision
of an aggregate, average, rate or index; checks claimed increments against
supplied observations; retains genuine integer/quantization constraints; and
keeps reporting precision separate from predictive uncertainty. It changes no
distribution formula, parser, numerical clipping, model, or call count. Two
synthetic tests exercise the real numeric-to-parser-to-distribution path with
a weighted average and a genuinely quantized count. They test wiring and value
preservation, not an LLM's empirical accuracy.

### A poor numeric result is not by itself an implementation defect

For [post 46576 / question 46836](https://www.metaculus.com/questions/46576/), the
[original run](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/43821735326/job/133146144763)
used the correct eleven-day horizon. Nasdaq's [official 27 November close](https://indexes.nasdaq.com/Index/Overview/COMP)
of 24129.50 falls between published P10=23972.284644 and P20=24489.434316.
No publication or percentile-conversion error was established. We do not fit a
blanket widening rule to these two adverse realized outcomes.

The original numeric logs include rationales and summarized research, but not
the complete source excerpts. We cannot establish whether the unsupported grid
claim originated in a retrieved source, research synthesis, or final estimate.

## Automatic, durable provenance

New automatic forecasts can produce a small receipt containing exact post and
question IDs, authenticated own-history forecast timestamp, generating commit,
model, bot label and source run. A receipt requires the exact fresh report object
created in the current automatic main-branch run and a consistent single-entry
readback. Recovered frozen reports, losing journal-prepare races, ambiguous
histories and absent timestamps do not inherit the current code's identity.

Receipts are stored in a separate `forecast-provenance` branch at
`forecast-provenance.json`. The branch must be initialized with an empty valid
manifest before deployment. The observer cannot create it or silently replace
a missing or malformed ledger. It uses the existing production GitHub token,
one bounded GET and at most one conditional PUT. It rejects redirects, verifies
the retrieved Git blob hash, and never retries an uncertain write. Limits are
1 MB and 2000 entries; exhaustion is reported rather than deleting old records.
The ledger contains no question text, research, probabilities, credentials or
publication permissions. It is separate from the publication journal.

Receipt work starts only after existing verified-publication output. Its failure
leaves provenance unavailable and does not reverse publication, reforecast,
change a journal claim, or stop normal successor scheduling. The observer has
bounded timeouts and no model, research or Metaculus write capability.

The daily read-only review opts in with `--runtime-provenance`, uses its existing
read-only GitHub token for one ledger GET, and combines it with the reviewed
historical manifest. Matching requires exact post, question and forecast time
at the official spot-scoring instant. Missing or conflicting evidence remains
unknown. A forecast selected only as a fallback for diagnostics cannot acquire
an official spot score through provenance.

Reports expose attribution coverage and source availability. They group genuine
matches by commit, model, bot label and retrospective/prospective evidence basis.
The historical forensic sample is explicitly separate from prospectively
collected records. Only spot scores and matching binary metrics are grouped by
version; time-weighted scores can cover multiple forecasts and are excluded from
these groups. The original time-period summaries remain available for continuity.

## Validation and interpretation

Required validation is the complete strict offline suite with blocked live
transports, workflow credential checks, and independent review of the exact
candidate. Focused regressions cover exact identity, old-report recovery,
conflicting provenance, unavailable/malformed ledgers, bounded no-retry
transport, continued publication after telemetry failure, and true versus
assumed numeric precision. CI results belong to the pull request receipt.

The production push activates the reviewed change under the existing workflow
and publication lock. An idle successful run verifies deployment and scheduling,
but cannot establish that a fresh receipt was written. That path awaits a real
eligible forecast; no live question is submitted for testing.

The sponsored GPT-4.1 model, existing USD5 rolling-seven-day search budget,
no-recharge policy, research phases, number of estimates and calibration stay
as configured. Improved live forecasting accuracy remains an empirical question
for future resolved outcomes; offline prompt tests do not prove it.
