# Geographic collection recovery, stage 5

This change is under offline acceptance and independent review. Overall status remains REQUEST CHANGES. It is not deployed and has not been exercised against real collection accounts or the platform.

## Admission and orchestration

Only new confirmed geographic admissions carry server-owned `collection_recovery_protocol=2`. The frozen Run configuration is unchanged. Ordinary prefilter admissions retain protocol 1; existing unmarked geographic tasks keep their original executor path. The initial Scheduler still chooses and holds its primary account; this change neither releases that ownership nor creates a second initial queue.

The geographic pipeline retains MentionExecution/ScopedExecution, geographic matching, risk evaluation, selection, collection receipts and delivery. It injects CollectionRecoveryRunner for each search round and selected detail. That runner owns typed decisions, the durable budget ledger, on-demand authorized account acquisition and fresh Route authority. It does not prelease unused backup accounts. All-busy waiting, account generations, unknown result barriers and hard stops are the same mechanisms used by ordinary recovery.

For each detail READ, the chosen actual account is known before the geographic attempt is created. Its immutable recovery binding identifies the shared READ, operation token, work and payload hash. A trusted ledger snapshot must show a safely settled failed READ plus persisted retry/switch decision before `fail_recovery_read` can release the same reservation for a replacement. The old attempt retains its account, capture account and failure; its replacement has a new attempt ID. This path does not consume the legacy single-auth-retry counter or exclude the selected candidate merely because its account failed.

Media is prepared before the actual source Route closes. Subsequent delivery requires the existing local readiness receipt; it cannot silently redownload with a missing Route. Unknown media preparation leaves the shared READ and original account operation pending. Geographic receipt construction requires a safely settled successful READ. A validated completed artifact can reconstruct a missing geographic capture/receipt without recollecting or rescoring already completed work.

## Continuation v3

App and Crawler use an explicit versioned protocol and a separate `continuation-v3.sqlite`. Stable logical query and batch identities own deduplication and cumulative search/author request charges. A session owns the actual account/generation, page, position and search ID. A fetched page and a consumed page remain distinct states.

Same-account sessions may consume a stored page tail across batches. On a safe account/generation transition, unknown or rejected cursor compatibility creates a new search session for the current keyword. Completed content and its original source provenance are retained and deduplicated. Old unconsumed pages remain recorded as `retained_not_reused`; this is an explicit continuity degradation, not a claim of uninterrupted pagination. A batch completed using multiple sessions can retain multiple original content sources. Its top-level account identifies the completing READ, not the source of every item.

There is currently no production issuer of trusted cross-account cursor compatibility evidence. A caller's `verified` string cannot grant that capability. An internal offline verifier seam tests the accepted-cursor branch only; those tests do not establish platform compatibility. Unknown/rejected compatibility uses the user-approved degraded new-session path.

Before a child declares a recoverable terminal READ failure, its exact continuation operation must reconcile known read checkpoints, retain spent request charges and record the old outcome. A failed or unknown SQLite/checkpoint commit stays unresolved; no timeout clears it. Browser/process drain and parent Route close are still separate prerequisites enforced by the shared runner. Known logical request-cap exhaustion is a typed `request_budget` stop; it does not replenish limits, rotate accounts, or fabricate an unknown database result.

## Budgets and remaining stages

The Run freezes work units (all planned capture rounds plus bounded detail work), eligible authorized accounts, the existing startup retry limit, and the agreed cumulative 3600-second mid-collection wait. Detail work is summed per logical keyword: each contributes the minimum of the task success limit, its keyword limit and its frozen candidate count. Mention rounds for the same logical keyword contribute detail work once, because selection ends later rounds. A normal empty detail can consume work without filling the task success quota, so the sum across keywords must not be capped again by the task success limit. Restoring an older incompatible frozen budget fails closed; it never tops up an existing Run. New accounts, sessions and Worker claims cannot replenish that ledger. Crawler logical page and author charges also survive new sessions. Verification, 429/shared cooldown, task cancellation, invalid execution authority and forbidden exit changes retain their safety boundaries.

Stage 5 reconciles known completed READ artifacts. Full Worker takeover of unknown operations, interrupted WAIT/disposition discharge, pending media/account settlement and final user-facing recovery/completeness reporting remain stage 6. Joint three-user independent-process acceptance remains stage 7. This stage does not claim those later gates passed.

## Compatibility and rollback

Do not run old and new binaries against active protocol-2 state or reinterpret v3 continuation as v2. Old tasks retain the old path; new pending operations must be drained or explicitly reconciled by compatible code before rollback. Code rollback is not permission to delete pending records, rewrite old attempts, reset budgets, reuse old Route authorization, or clear account isolation. No migration of old pending tasks is included.

Per-stage scope, exact hashes, frozen offline logs and independent review verdicts are maintained in the sibling `evidence/stage5/` record. Test replacements for child/browser/platform calls are explicitly separate from real business acceptance.
