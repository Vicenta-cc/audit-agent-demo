# Collection recovery: Worker takeover and reporting

This is an isolated, uncommitted implementation from the fixed deployed baseline plus reviewed S1–S5. Overall status is REQUEST CHANGES. It has not been deployed or exercised with real collection accounts.

## Existing execution ownership

Only server-marked ordinary/geographic admissions opt into automatic collection recovery. The existing Scheduler, execution FD, Run/Job, claim heartbeat and initial account queue remain authoritative. A Worker resuming an already-started marked task reuses its original configuration and business progress; the on-demand pool obtains each actual account with fresh authorization. Losing access to the original selected account does not replace task/user authority checks. Unmarked tasks retain their original recovery behavior.

A known transient deferral retains the current Worker/heartbeat, waits against the existing cumulative Run ledger and reconciles before reentering the pipeline. Exhausted budgets and hard stops become interrupted tasks with retained evidence. Started local-resume commands reuse the original request key and do not repeat preparation. A typed terminal deferral ends that command invocation without clearing pending operations or replenishing budgets. Unknown command outcomes remain protected.

With authentication required, marked tasks route existing resume/finish actions through the durable local-resume command and the normal Worker claim. Enqueue verifies owner, active user, open admission and HELD execution state in the same transaction that queues the original admission and Run; original request keys remain idempotent. Finishing collection records `collection_finalized` before analysis drain and cannot reopen crawling. Legacy task controls keep their prior route.

The short local-resume projection holds the actual creation-database writer transaction while updating the Job. Its nested commit fence reuses that exact verified Run/claim writer, rather than opening a second writer against itself. Independent process claim replacement remains blocked until the protected projection completes.

## Reconcile before another READ

New marked reads retain their terminal receipt in a private exclusive file behind the inherited FD protocol. A receipt is not a cleanup proof. The reconciler separately verifies immutable work/attempt/account/Route identity, the exact result artifact and hash, resolved media state, the original account operation/generation, an actual exclusive account FD, stopped child groups/profile and old Route state.

An already-persisted S5 READ receipt remains valid evidence without a new terminal file. Missing result artifacts, unknown mutations, unresolved media, unregistered old launches and live original owners remain isolated. The reconciler does not regenerate output from a provisional file or invoke the platform to guess an old result. Account settlement occurs under the original generation/lock contract; Run authentication/shared-fault accounting and READ settlement then commit atomically and idempotently. Old partial authentication charges are retained.

Platform verification is recorded before releasing the account. An unknown risk-notification result retains the original pending operation and never triggers another account. No new Worker may replay the notification merely because its completion acknowledgement is missing.

## Waiting and continuity

Wait intervals, launch counters, authentication failures and short retries remain bound to the same frozen Run budget. A restored wait charges elapsed time instead of starting a fresh allowance. The original WAIT decision remains immutable; trusted reconciliation records a separate resolution. Clearing a shared cooldown alone is insufficient.

An exhausted account-pool wait compares each failed account with its own authentication/profile generation. Another account's different generation is not recovery evidence. A verified refreshed candidate can resume, while every failed old generation remains excluded and is checked again under the actual account lock. The refresh neither refunds aggregate usage nor replenishes that work/account's short-retry allowance.

Shared recovery requires a trusted matching recovery proof. No production cross-account cursor issuer or automatic shared-platform probe is invented here. In the absence of such proof, including unresolved 429/shared limits, collection waits within its remaining allowance and then defers with preserved progress. A missing/unknown business commit is not treated as resolved just because the recovery ledger can be read. Unverified states cannot cause rapid pipeline reentry.

For geography, S5 continuation rules remain: known completed artifacts can be reused; unknown/rejected cursor compatibility permits a new current-keyword session only after a safe old operation ends. A missing terminal/checkpoint or unknown continuation mutation stays protected. This stage does not silently migrate active v2/v3 operations or infer rollback from an absent receipt.

## Frozen public report evidence

Both paths publish a deterministic recovery summary with counts, bounded reason codes and actual geographic continuity degradation. Account IDs, operation tokens, paths, credentials and exit addresses are excluded. The summary is validated, frozen into report source/statistics and included in the snapshot hash and subsequent report-read validation. A structured Chinese disclosure states when a new search may duplicate or miss results. A lack of recorded degradation does not claim complete platform coverage.

Geographic takeover can defer before constructing its executor. In that case the summary reads the persisted execution through the frozen geographic contract and verified Run/Job/plan binding. A missing or mismatched source is a typed reconciliation deferral, never evidence of zero degraded sessions; an early failure cannot replace prior degradation with an empty projection.

Main collection, analysis resume and finish-collection analysis drain read the existing ledger and verified geographic execution without constructing a collector or browser. Completed takeover refreshes this evidence under the current heartbeat before reserving a new report generation. Missing, mismatched or unreadable evidence defers completion/publication; exhausted wait budgets are disclosed from their durable totals. Existing STARTED/PUBLISHED report receipts bypass refresh and retain their frozen evidence.

The validated final summary and Job `completed` status commit in one fenced SQLite UPDATE. Only the recovery-summary field is merged into control, preserving concurrent stop/pause fields. Once that commit is confirmed, the finally path does not rewrite or recompute it. A crash before commit exposes neither completed status nor its new summary; a crash afterward retains both for report freezing. REPORT_GENERATING takeover admits only the current valid claim, retains user/task authorization, and returns to existing report-receipt reconciliation without replaying an unknown provider operation.

Existing report-generation and publication receipts remain authoritative. Unknown provider operations are not replayed to regenerate a summary; already-frozen reports retain their original evidence. Old reports without recovery metadata retain their original hash rules.

## Acceptance and rollback

The sibling `evidence/stage6/` record contains frozen scope, offline results and independent code/architecture verdicts. S7 joint three-user acceptance remains separate. Keep failed evidence and unresolved limitations visible; offline replacements do not establish real browser/platform compatibility.

Rollback must not run an old writer against unresolved new recovery state, delete pending records, reset budgets or rewrite historical attempts. Reconcile/drain with compatible code first. No commit, push, merge, deployment, service restart, real login or platform collection is authorized.
