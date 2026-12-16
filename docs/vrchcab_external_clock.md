# Fallback for missed GitHub schedules

The normal quarter-hour schedule and the immediate successor after verified
publication remain in place. A separate hourly ChatGPT task checks for a
quiet production workflow. It can change one public UTC timestamp in
`vrchcab-clock.txt` on the dedicated `vrchcab-clock` branch. The marker has
no execution parameters. Only that branch contains the marker. It is never
merged into the source or publication state.

The clock job runs on an owner push and has no API permissions. It never
checks out code or reads the file. On completion, the recovery workflow on
`main` verifies the event metadata, checks out only its own trusted revision
and rechecks the production workflow independently of the clock. It takes
no inputs from the branch, its artifacts or its commit message.

After at least 45 minutes without production activity, the existing checks
may request **one fresh main pass**. Active work, ambiguous history, a
funding pause or a failed model/publication step prevent recovery. A clock
tick never retries an old job or clears a reservation. The main workflow
retains its publication lock, journal checks and spending limits. A native
run can race a dispatch after the last read. A second inventory pass may
then be queued, subject to the same lock and checks.

The hourly clock also recognizes a first-attempt failure when Metaculus
rate-limits the initial inventory read. It checks the completed steps of
the production job. `Run bot` must have failed,
`Initial Metaculus inventory rate limited` must have succeeded, and
`Queue next automatic pass` must have completed its no-op successfully.
Both steps that handle an encrypted comparison input must have been skipped.
The offline checks and funding gate still apply. Error text alone cannot
qualify an older run. This signal wakes the same main-branch recovery, which
checks the run's cooldown receipt and recent history before requesting a
fresh inventory pass. An outstanding Metaculus `Retry-After` also applies
when a newer production run has replaced the one that received it.

Check the sequence in Actions by looking for `Vrchcab external clock`, then
`Recover automatic forecast startup` on main and the `STARTUP_RECOVERY`
result. A recent production run should give `automatic_run_recent`. Only
`one_fresh_automatic_run_requested` indicates an acknowledged dispatch.
Verify the fresh production run separately.

If GitHub's active-workflow filter reports a positive count with an empty
page, recovery checks the matching status across the entire repository on
main. Only a complete, validated page can clear this check. An active
production run, inconsistent data, or a truncated page prevents dispatch.

Clock completions also check the daily accuracy report after 09:00 UTC.
Production deployments and production completions during 09, 15 and 21 UTC
can wake the same check. The native daily review is scheduled for 07:43 UTC.
The read-only review itself accepts these wakes on trusted main. Under its
own concurrency lock it checks for a dated completion receipt. If missing,
it records the day's fallback attempt before reading outcomes in the same
job. It never dispatches another workflow. The completion receipt is stored
only after the inventory is complete and the score archive exists, even if
the separate native health check raised an alert. The report remains in
`resolved-forecast-review`; a skipped wake or an attempt receipt is not a score.

The fallback covers schedule delays. It still requires a functioning ChatGPT
task and GitHub connection, push event delivery, Actions runners and API.
To stop just the external clock, pause the ChatGPT task or disable
`vrchcab_clock.yaml`. To stop automatic production, disable
`run_bot_automatic.yaml`. Never rerun an uncertain publication.
