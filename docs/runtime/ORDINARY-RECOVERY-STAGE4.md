# Ordinary collection recovery, stage 4

Status: REQUEST CHANGES. Development worktree only. No deployment or platform acceptance.

The implementation starts from deployed App 6bf86a79d6671bcf4f9d13055052a99edbc58a30 and Crawler d7cd7f439cf12b83c360c00f37e518d6aa86a260, plus reviewed stages 1–3. This stage enables the protocol only for newly confirmed Douyin search investigations using ordinary select/compare prefiltering. The copied admission payload carries collection_recovery_protocol=1; existing confirmed business snapshots and unmarked tasks retain their compatibility path. Geographic entry is unchanged until stage 5.

## Boundaries

Initial account waiting remains in Scheduler. The new ordinary entry bypasses the old whole-sweep backup leases and the once-per-keyword authentication retry. Each candidate search or selected detail READ uses the common on-demand pool and durable recovery runner. Scheduler primary ownership is retained. Actual-account launch verifies current claim, task and user authority, the protected operation, generation, real account FD and fresh account grant. It updates the admission resource account atomically before spawn; it does not transfer the Scheduler primary lock.

The child opt-in receipt channel carries typed failure evidence and exact operation/account/attempt/work identities. Legacy stdout classification is not a fallback. Child startup retries are disabled only for this protocol; the parent owns the frozen allowance from the selected producer dy_config.py literal. A receipt is usable only after child drain and the actual original Route close. Missing or conflicting results retain pending ownership.

The runner retries READs only. It records a known read result and output hash separately from business ingestion. Media preparation occurs under the original Route before close and is not blindly replayed. An unclassified preparation failure retains both the original account operation and Run attempt as pending, even when the child READ itself has a known receipt; this blocks every new work item until reconciliation. A crash or unknown commit must reconcile its original token/hash. Existing completed artifacts are replayed to ingestion only after identity/hash verification and checking existing task results. Existing analyzed contents are preserved. Keyword scoring, comparison arm and completion have a separate fenced ordinary progress journal. Candidate display files are not recovery authority.

## Budget and continuation

Freeze U = unique keyword count + min(total selection limit, keyword count × per-keyword selection limit); P = initial healthy authorized pool membership, including busy accounts; R = configured producer startup retries. Maximum READ launches remain U × P × (R+1), across accounts and claims. The frozen short allowance covers startup/homepage/readiness, empty output, and a known failed search READ with code `READ_TIMEOUT`; these share the existing work/account counter. Other search/detail network failures do not acquire that allowance. Waiting follows the stored policy described in [claim-local waiting](COLLECTION-LOCAL-WAIT.md); first Scheduler waiting is excluded. Existing request-kind limits and fixed-exit controls remain authoritative.

Authentication failures are generation-scoped. Busy scans do not consume authentication retries. A local retry prefers its prior account but scans other eligible accounts when that account is busy, revoked or unhealthy; preference is not a continuation binding. Unknown-scope homepage timeouts get only the explicitly bounded diagnostic policy; matching exit/phase faults become shared waiting. 429 retains shared cooldown. Verification recovery now follows [the account-isolation policy](EMPTY-VERIFICATION-RECOVERY.md); original unknown outcomes still require reconciliation. Account-only revocation is separate from task or user loss. The selected content is not blacklisted merely because its account failed.

Ordinary collection has no verified portable cursor. A retried search is a new session for the current keyword, and the attempt ledger preserves account, Route, exit and work provenance. Previously completed keywords/details survive. Duplicates, changed pagination and omissions remain possible; no complete-pagination claim is made. Geographic cursor/session changes are stage 5. User-facing continuity reporting is stage 6.

## Current limitations and later gates

Known SQLite busy currently conservatively defers if safe durable wait accounting cannot be established. Shared cooldown without an integrated trusted recovery probe defers. Unknown operation/close/commit, delivery-pending artifacts and interrupted wait accounting require original-operation reconciliation; full Worker takeover is stage 6. No claim of automatic recovery through those cases is made at stage 4. Each attempt has a durable monotonic sequence. Live execution and restoration use one selection path and the shared typed policy; an immutable disposition and its local retry charge are committed together. Missing chronology requires reconciliation; UUID order and wall-clock order are not authority. Verification and execution/exit hard stops remain effective across work IDs.

Frozen scoring settings prevent defaults from changing on resume. Mutable lexicon/provider source revisions are not newly snapshotted here; existing ranked results are reused, and the existing task rule/prompt snapshot remains authoritative. Offline producer/Route substitutes do not validate real cross-account pagination or production three-user throughput.

## Rollback

Do not mix old and new writers against an active version-1 recovery task. Stop new protocol admission before rollback and reconcile or retain in-flight pending operations using compatible code. Do not delete recovery journals, pending rows, authentication generations, or unknown result receipts to make the old version run. These worktree changes authorize no rollout, merge or service restart.
