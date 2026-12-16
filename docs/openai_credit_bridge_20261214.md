# Bounded temporary OpenAI funding route

## Status

Activated under the owner's separate USD 10 promotional-credit approval on
2026-12-14. PR #70 merged at 20:26:15 UTC as
`b5c3005413cd4c1be71dbb564227543279dd4ce5`; its tree exactly matches the tested
and reviewed candidate `67d0417241ed75084ba959c116c51ffb4c0bf4e5`.
The dedicated project/key and scope/approval variables are installed, and
`VRCHCAB_AUTOMATIC_FUNDING_SOURCE=openai_credit_bridge` selects this route.

Live runs [#2677](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/49384748124)
and [#2678](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/49385592907)
each produced one forecast verified by Metaculus readback. The subsequent
[run #2679](https://github.com/mcabejsek-creator/metac-bot-template/actions/runs/49386601284)
failed with a generic request error; the publication guard rejected its partial
report. This demonstrates the safety boundary, not a fully healthy campaign.
The underlying request/checkpoint cause was not recoverable from that log.

At approximately 20:46 UTC, the provider dashboard showed USD 0.43 billed for
the dedicated project/key and USD 99.57 remaining from the USD 100 promotion.
No billing plan or payment method was added. These dated provider observations
are distinct from the conservative application reservations. The restricted
Chat Completions key has a configured USD 10 monthly spend limit and expires
**2027-01-08 20:24:25 UTC**, before the code's campaign cutoff. This document
does not authorize new keys, credit, personal spending, or renewal.

## Purpose and scope

The sponsored account can pause at its protected USD 5 reserve. An explicitly
approved temporary OpenAI allocation can use the existing GPT-4.1 forecasting
model directly, with GPT-4o mini for parsing and summarization. Research still
uses the existing fixed-price Perplexity Search allocation of USD 5 per rolling
seven days. Those two allocations are separate.

Changing only the default model would leave paid parser and summarizer requests
on OpenRouter. In addition, library-level retry settings do not necessarily
limit the number of HTTP attempts. All three model roles therefore use the same
narrow direct adapter and persistent reservation manager.

## Fixed policy

- Campaign: `openai-credit-bridge-20261214-v1`.
- The lifetime limit remains **USD 10.00** from the original promotion.
- No daily, weekly, monthly, process-restart, or year-change reset.
- No new request on or after **2027-01-09 00:00 UTC**.
- GPT-4.1: temperature 0.3, at most 8,192 output tokens.
- GPT-4o mini auxiliary roles: original default temperature, at most 16,384
  output tokens, preserving the model's natural output ceiling.
- Text-only payload, at most 100,000 serialized UTF-8 bytes and 32 messages.
  Input reservation is serialized bytes plus a 1,024-token framing allowance.
- Standard service tier, one completion, no tools, streaming, redirects,
  background jobs, configurable endpoints, SDK retries, or provider fallback.
- Every actual HTTP POST receives its own acknowledged reservation first.
  Until a valid receipt is durably recorded, the full bound stays in force.

On 2026-12-16 the owner approved counting confirmed usage with a 20% safety
margin across the existing campaign. Each read validates every original bound
and receipt at the fixed uncached rates. No rows are rewritten or discarded.
Missing or inconsistent receipt data on a completed row blocks further use.

- `reserved_usd` sums historical bounds and can exceed USD 10.
- `accounted_usd` counts 120% of confirmed usage plus 100% of outstanding
  bounds. Subtracting it from USD 10 gives `remaining_usd`.
- `admission_room_usd` also protects the possible 20% margin on all outstanding
  calls. Each new call must fit at 120% of its full bound, even if all other
  requests settle at their maximum. Research starts only if at least four
  minimum primary calls fit with their margins.

These are application estimates. Only the provider can report actual billing
and the grant balance. An older reader may reject historical bounds above
USD 10. Keep the ledger intact even if the source is disabled or rolled back.

## Persistence and failure behavior

The existing global publication concurrency group remains unchanged. The new
encrypted budget sidecar uses the existing authenticated journal, its encryption
codec, and conditional GitHub writes. It has a distinct campaign marker and
never creates or resets the publication journal. A registered missing sidecar,
malformed policy, price discrepancy, unacknowledged write, or backwards clock
blocks further model work. Interrupted initialization can only register the
already existing authenticated sidecar.

An uncertain request remains fully reserved and blocks that post after a
restart. A process-local latch also stops subsequent calls after an error or
cancellation. Semantically invalid but completely acknowledged parser responses
may be retried by the existing formatter; every such new POST is separately
reserved. Neither SDK retry machinery nor a request-level transport retries a
possibly billed POST.

Both tournament inventories complete before any budget initialization. Existing
question selection and publication receipts remain authoritative. A new check
before saving a fresh publication plan prevents the SDK from publishing a
partially generated report after it catches a model or summarizer failure.
The fresh-report boundary also rejects recorded generation errors, including
parser-validation exhaustion after otherwise successful HTTP requests. An
intermediate formatting retry that eventually succeeds is still permitted and
each of its requests is accounted for separately. This extra completeness rule is
specific to the OpenAI route; existing sponsored-route behavior is unchanged.
Confirmed or uncertain Metaculus POSTs retain their existing recovery rules.

Known cap/expiry stops produce `funding_paused`, zero new verified forecasts, and
no successor request. Journal, credential, transport, and malformed-response
failures remain operational errors. Health and recovery recognize both the new
`Forecast funding paused` marker and the historical `Sponsored funding paused`
marker. Successful idle runs still do not prove available funding.

## Read-only incident diagnostics

The manual `audit_openai_allowance_readonly.yaml` workflow authenticates the
existing campaign twice through at most four GitHub Contents GET attempts.
It prints only aggregate reservations, remaining allocation, completed/unfinished
counts and a bounded status for the incident post 47095. It never initializes
state, resets a reservation, exports decrypted rows, calls Metaculus or binds an
OpenAI key. Missing, invalid or changing state fails closed. Its separate
concurrency group cannot displace a pending publisher.

Generic model request failures now include only fixed phase and exception-category
labels. These distinguish reservation, transport and completion-checkpoint errors
without publishing exception text, URLs, response bodies, prompts or credentials.
Existing explicit response errors and cancellation behavior are unchanged. The
same failure latch, single-POST rule and full hold for uncertain calls still apply.
These additions improve future evidence; they cannot reconstruct an exception
discarded by an earlier deployed version. A completed receipt does not prove a
published forecast, and an unfinished reservation does not prove a billed call.

## Activation gate

Activation required all of the following. Preserve these gates for any later
deployment; the implementation itself does not grant authorization:

1. Explicit owner approval of this **USD 10 lifetime allocation** and temporary
   funding-source change.
2. Current inspection of the intended organization's available grant, expiry,
   and billing state. Check for other consumers of the shared grant.
3. A dedicated project/key created through the secure key setup flow. Add a
   provider-side hard limit when available and verify its actual enforcement
   setting. An alert is not a hard limit. Never place an admin key in the bot.
4. Secure installation as `VRCHCAB_OPENAI_BRIDGE_KEY`; never reuse
   `VRCHCAB_OPENAI_TEST_KEY` or a generic `OPENAI_API_KEY`.
5. Full offline CI on the exact candidate head and completed external Codex
   review with no unresolved material findings before deployment.
6. Configure `VRCHCAB_OPENAI_BRIDGE_ORG_ID` and
   `VRCHCAB_OPENAI_BRIDGE_PROJECT_ID` to the verified dedicated scope;
   `VRCHCAB_OPENAI_BRIDGE_APPROVAL=APPROVE_OPENAI_BRIDGE_10_USD_20261214`;
   `VRCHCAB_AUTOMATIC_FUNDING_SOURCE=openai_credit_bridge`.
7. Verify the first eligible ordinary run through publication readback, usage
   receipts and the persistent allowance. No rerun of an uncertain attempt.

Absent configuration defaults to `metaculus_sponsored_openrouter`. Unknown mode,
missing approval, missing dedicated key/scope, wrong workflow, or attempt > 1
fails closed. The dedicated key is bound only to the approved `Run bot` step.
Disabling the bridge is not permission to erase its ledger. Reverting the source
to the donated account retains its original identity and reserve checks.

## Limits of this change

This funding route does not repair delivery of GitHub scheduled events. Existing
scheduler evidence and the open support investigation remain separate. It does
not improve or establish forecast accuracy, change the forecast model family,
restart the ended Sol experiment, change Perplexity spending, or purchase credit.

## Offline validation

The original bridge candidate in PR #70 passed all **1,153** repository regressions with
`python -B -m tests.run --strict-known-bugs`; the report recorded zero failures,
errors, skipped tests, known failures, or unexpected live attempts. Targeted
coverage includes actual installed SDK typed parsing, runtime capacity-one
execution, cancellation before and after transmission, missing reservation and
completion acknowledgements, encrypted CAS persistence, shared role accounting,
month boundaries, expiry, partial-report publication rejection, both inventory
boundaries, and legacy/current health markers. These are implementation checks,
not evidence of a funded live forecast or improved accuracy. Exact-head hosted
CI and external review are separate release gates recorded on the pull request.
The parser-publication regression was observed failing on the original
candidate, then passing with the report-error guard. It runs the installed SDK
with one exhausted parser and one surviving estimate while every mocked HTTP
request completes and remains recorded. A companion test permits a recovered
formatting retry and confirms frozen-report recovery cannot repeat publication.

## Pricing and platform references

Prices were checked against the official model pages on 2026-12-16.

| Model | Input USD / million tokens | Output USD / million tokens |
|---|---:|---:|
| GPT-4.1 | 2.00 | 8.00 |
| GPT-4o mini | 0.15 | 0.60 |

- https://developers.openai.com/api/docs/models/gpt-4.1
- https://developers.openai.com/api/docs/models/gpt-4o-mini
- https://developers.openai.com/api/docs/guides/spend-limits
- https://developers.openai.com/api/docs/guides/chatgpt-api-credits
- https://developers.openai.com/api/docs/deprecations

Provider hard-limit enforcement can lag and its monthly reset is distinct from
this code's lifetime allowance. The bridge stops before the verified grant
expiry and before the documented direct-API shutdown of these model versions.
