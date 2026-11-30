# Stage 3: account acquisition and settlement

Overall status: REQUEST CHANGES. This stage supplies the on-demand account API
for stage 4/5, with account safety guards used by common resource/Route/login
callers. Ordinary and geographic collection still use their old business entry
points until those integration gates pass. In particular, the old preleased
rotation list is not yet replaced in those executors; the new API itself leases
one candidate at a time and never reserves unused backup accounts.

## First selection

The existing Scheduler still scans busy accounts and polls the same queued Run.
There is no new initial queue, admission type or resume entry point. If a grant
is revoked after selection and `AdmissionStore.start` rejects it, only a proven
never-started claim returns to QUEUED: no Job, pipeline start, recovery flag,
admission execution token or possible collection launch may exist. Run and
admission updates are atomic, keep the original charge and reservation, and
revalidate the user. Started or ambiguous work cannot use this reset.

The primary account lock still belongs to the existing Scheduler for its normal
lifetime. This stage does not implement primary-account release or Worker
yielding. Cross-task contention uses nonblocking candidate scans and bounded
waiting, so a task cannot wait indefinitely while holding a temporary backup.

## Mid-collection API

`OnDemandAccountPool.claim` uses the frozen Run budget pool, current healthy
account snapshots and live authorization. A busy candidate is skipped. Actual
credentials are read after the account lock, with grant checks after locking and
after the durable account intent. A revoked candidate never reaches the caller;
a different authorized candidate may be scanned. Task/user authority is checked
separately from the Scheduler's original account so revoking A does not by itself
revoke the entire Run. Legacy `assert_execution` retains its previous behavior.

All-busy scanning consumes no authentication retries or launch allowance. Only
after a full scan does the pool enter the shared persistent wait allowance;
each poll is at most one second and checks execution/cancellation. Waiting ends
before the caller's business body. Initial Scheduler waiting is excluded.
Known shared cooldown, unresolved Run attempt, unresolved account operation,
clock uncertainty and exhausted launch budget return a defer reason to the
common recovery controller; they do not trigger account cycling or erase state.

The pool resolves and authorizes the candidate's Route configuration but does
not carry a prior Route as authority. The executor must obtain fresh actual
Route/request/media authority and recheck the fixed exit for every operation.
The pool's candidate intent token is deterministically derived from the stable
Run ID, Job ID, caller token and account ID, never the replaceable Worker claim.
Run-local caller tokens therefore cannot collide between tasks sharing an
account. After a pre-start grant rejection, the next candidate has
a distinct intent. Replaying any used candidate token cannot rerun its body.

## Authentication and ownership

`protected_account_operation` runs inside an already-held account FD. Its
pending intent records account, Job, owner, credential revision and Profile
generation. The original owner retains a duplicate FD until both resources
have drained and a known outcome has committed. Borrower inactivity alone is
insufficient: the underlying Route owner must also finish closing.
Each attempted entry has a persisted `begin_nonce`, claimed atomically with
the intent. Concurrent callers of the same operation cannot both enter the
body. A losing caller cannot settle the winning caller's pending result; an
unknown begin reply is reconciled only against that invocation's nonce.
Custom `stopped_check` callbacks must return only confirmed drain facts and
remain short, nonblocking local checks: owner maintenance may invoke them.
The default uses the bounded local Route check. Database corruption, unreadable
state and unexpected guard errors must propagate as infrastructure failures;
only confirmed pending/live ownership is treated as an unavailable account.

The caller explicitly confirms success, a known non-authentication failure, or
a typed platform authentication failure. Exception class names and text do not
settle authentication. Normal context exit without a confirmed result also
remains pending. Authentication failure must identify the platform producer,
`ACCOUNT_AUTH_INVALID`, actual account, operation token, revision and generation.
The account's invalidation and operation settlement commit in one account-DB
transaction. Unknown commits are read back by the original token; maintenance
may retry settlement but cannot launch collection.

After owner death, pending survives. A newer revision, ordinary account save,
browser drain or TTL alone cannot resolve it. Verified v2 login recovery needs
the exact pending-token set, a stopped Profile/Route proof under the account FD,
and the existing verified login commit. No real login is executed by this stage's
tests. Legacy login, management mutations and fresh Route/lease callers respect
the pending guard; these are affected shared callers outside prefilter business
orchestration.

## Integration and rollback requirements

Stage 4/5 must wire the pool, account intent and Run attempt in the documented
order. `pending_for_job` covers a crash between account intent and Run attempt.
The recovery ledger remains budget/operation evidence; ordinary/geographic
content, cursor, delivery and receipt stores remain their own facts. An account
must not be released or a new account started while any old resource or outcome
is unresolved.

The account-operation tables are additive and initialized with the existing
account schema; adding them does not activate new collection behavior. Once
pending operations exist, old binaries that ignore these guards cannot safely
share or resume that runtime. Rollback must drain or reconcile active operations
under the new protocol and retain their records; deleting pending rows is not a
rollback procedure. No deployment or mixed-version execution is authorized.

Offline tests cover the real account file locks, SQLite ledgers and grant checks,
with independent lock-holder/crash processes. Route transport/probes and platform
collection are substituted or absent. These tests do not prove real-platform
three-user throughput, cross-account cursor compatibility or final recovery UX.
