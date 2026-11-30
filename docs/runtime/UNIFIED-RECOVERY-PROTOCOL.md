# Unified recovery protocol, stage 2

## Search READ timeout recovery amendment

The historical stage description below is retained. Search `READ_TIMEOUT` now
uses the existing bounded retry/rotation path once its failed READ, original
cleanup and authority checks are confirmed. Fault scope remains unknown when
unproven. Two accounts returning this code are not alone proof of a shared
outage; explicit shared failures, rate limits and fixed-exit stops still apply.
The frozen launch and work/account retry counters are unchanged.

Historical `fault_scope_unconfirmed` WAITs are reconciled through the original
artifact/ownership checks and `record_disposition`. The old decision and READ
receipt remain immutable; `disposition_resolution` records the next decision,
artifact hash/reference and resolving claim. Its retry charge commits in the
same transaction. Runner and report projection read the effective decision.
Pool exhaustion reuses the existing authorized-generation scan; it does not
create a new wait manager or replenish the frozen counters.

For a drained failed search, reusable timeout partials must have completed-search
markers matching the exact original READ identity. The existing result envelope,
hash, settled attempt and Route provenance checks still apply. Ordinary searches
merge these rows through the existing deduplication and candidate-cap path;
geographic searches continue to use their existing continuation aggregate instead
of merging a second time. A replacement session preserves charged request usage
and records continuity degradation; it does not prove cursor portability.

Rows containing these effective decisions use the existing
`collection_recovery_runs.protocol = 2` field, upgraded atomically with the
resolution. This is a record-format fence, not a business strategy switch.
The frozen `plan.protocol_version` remains 1. The old implementation rejects
row version 2 for snapshots, receipt lookup and mutations, rather than silently
ignoring the next action. Do not downgrade such rows or delete history to roll
back. An old Worker must not take over them; use the compatible reader to finish
or safely defer the original task. Records without an appended effective
decision remain format 1, including new live timeout retry/switch decisions.
That format remains readable by the old binary, but its timeout classification
and partial-result handling differ. Format readability is not behavioral
compatibility: do not mix old/new Workers or roll back active timeout recovery
tasks merely because their row is still version 1.
Special historical-scope resolution handling is needed only for unfinished
scope WAITs; retire that compatibility path once those tasks are settled while
retaining their audit records and the common effective-decision reader.

Offline evidence and stage gates are recorded in the independent timeout
worktree's `PLAN.md` and `evidence/`. These are not production acceptance.

## Original stage 2 description

Status: not connected to collection. Overall REQUEST CHANGES. This stage adds
shared decisions and durable accounting; it does not enable account rotation.
The implementation base is App `6bf86a79d6671bcf4f9d13055052a99edbc58a30`
and Crawler `d7cd7f439cf12b83c360c00f37e518d6aa86a260`, with reviewed stage 1
safety changes. These are not yesterday's account orchestration commits.

## Public boundary

`collection_recovery.decide_recovery` accepts typed facts and checked context.
It does not parse exception messages, lease accounts, sleep, call a platform,
or change ordinary/geographic progress. The result is a policy decision, not
a permission token. Every retry/acquisition still needs current Run authority,
account authorization, exclusive ownership, fixed exit and request authority.

The actions are continue, retry the current account, switch account, wait and
resume, or stop/defer. Stop/defer is not an instruction to erase results or mark
every recoverable Run permanently failed. Expiry of one polling interval is not
expiry of the cumulative recovery allowance.

Lost execution/cancellation and invalid fixed exits prohibit new collection.
Verification-account recovery follows the 2026-11-26 policy in
[empty and verification recovery](EMPTY-VERIFICATION-RECOVERY.md). Single-account revocation may select another
authorized account after settlement; it is not equivalent to task revocation.
Actual empty results enter bounded retry/rotation under that policy.
Local browser/search/network failures may retry
locally, then select another account. Exhausting the local counter does not
exhaust the entire pool. Unknown fault scope, shared exit failures, rate limits,
SQLite contention, pending close and unknown outcomes require their specific
wait/reconciliation path.

For a committed mutation, read/reuse its exact receipt. For a mutation whose
outcome remains unknown, a generic `result_reconciled` flag cannot authorize
retry: the producer must establish the actual outcome and original receipt or
rollback. An unknown read may be abandoned only after the old operation ends
and trusted reconciliation permits it; incurred usage stays charged.

## Evidence adapters still required in later stages

The fixed baseline reuses `CrawlerAuthenticationError` for geographic pool
exhaustion and missing leased accounts, as well as real platform authentication
failure. The class name alone cannot authorize retirement/rotation. Similarly,
generic timeout text, old geographic error class strings and
`PROXY_UNAVAILABLE` do not establish fault scope or rollback.

Stage 4/5 must preserve producer evidence (source, code, phase, effect, outcome,
actual account, original operation token and receipt), including across the
child boundary. Existing `CrawlerVerificationError`, explicit admission/Route
codes and protocol-specific retry receipts retain their meaning. An upstream
retryable flag is scoped to that exact operation, not blanket permission to
switch accounts. The ordinary and geographic paths will call the same policy;
stage 2 unit parity is not proof that those production call sites are connected.

## Budget ownership

Freeze protocol version, planned work units U, distinct eligible pool P and
the platform's existing local retry limit R once at first collection. Launches
are bounded by `U * P * (R + 1)`. Restart, new login and new search sessions do
not add work units or reset counters. U must represent the finite confirmed
collection plan, not a growing count of retry sessions. Pool membership at
freeze is a budget input, never a permanent grant; use-time authorization is
mandatory. Newly granted accounts do not silently enlarge an active budget.

Local retry counts, authentication failures and busy scans are distinct.
Meaningful durable progress can end an incident, but cannot refund aggregate
launches, authentication failures or waiting. A failed A and B do not exclude
healthy C merely because A/B exhausted local retries. Shared failures use a
shared cooldown/probe path, rather than cycling through the remaining pool.

For legacy records without `wait_policy`, the cumulative mid-collection wait allowance is 3,600,000 ms per Run.
Initial Scheduler waiting is excluded. Account/resource/reconciliation waits
share this allowance; ordinary collection time does not. Waiting is recorded
durably so a crash cannot reopen a fresh allowance. A short wait ending merely
allows another safe check. Exhaustion returns a defer/stop decision retaining
progress. No scheduler state, initial admission entry or worker yielding is
introduced here.

New records explicitly using `wait_policy: claim_local_v1` instead share one
3,600,000 ms monotonic local waiting allowance within the active execution claim.
They do not write periodic elapsed-time receipts. A replacement Worker claim
may receive a fresh local window: exact cross-Worker elapsed seconds are not
preserved. Durable launch limits, operation receipts and unknown-result guards
remain. See [claim-local waiting](COLLECTION-LOCAL-WAIT.md) for protocol selection,
bootstrap discovery, evidence and the non-transparent rollback boundary.

Existing shared request pacing, account pacing, Route/request/media authority
and probe budgets remain authoritative. A recovery launch ceiling is not a
replacement for them. In policy context, `request_headroom=False` means a known
hard execution/request budget is exhausted; temporary rate or capacity limits
must be represented by the wait/cooldown evidence instead. The baseline's
`tools/trial_limits.py` is explicitly trial-only and is not adopted as a normal
Run policy. Concrete per-kind accounting and U/R mapping must be verified at
the stage 4/5 integration gates before collection is enabled.

## Integration and rollback gates

Stage 3 supplies authorized on-demand leases, authentication settlement and
pending generations. Stage 4 connects ordinary progress. Stage 5 connects
geographic attempts/receipts and new search sessions; cursor incompatibility
does not prohibit task recovery. Stage 6 connects existing Worker takeover and
reporting. Each stage needs offline evidence and independent review.

The protocol is explicitly versioned and installed only by an explicit caller.
No legacy active Run is silently migrated. New protocol records must not be
written by mixed versions. Rollback must retain pending state and original
tokens; deleting a pending ledger is not rollback. The stage 2 module is not
imported by production collection or startup, so adding it does not itself
create schema in a running environment.

The stage 1 file/SQLite boundary is unchanged: a valid file rename followed by
a database failure may leave an orphan, and file existence is not proof of task
completion. Unknown local commits require their exact token/payload receipt;
never replay an entire side-effecting business method to overcome SQLite busy.
