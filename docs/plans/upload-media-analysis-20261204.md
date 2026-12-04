# Batch uploaded media implementation

Baseline: App `026472e` (parent `c8236ed`), Crawler `a8cc731` unchanged.
Branch: `codex/upload-media-analysis-20261204`. No push, deployment, or running-service switch.

## Product contract

- One uploaded file is one audit subject; mixed images/videos are analyzed independently and summarized together.
- All bound valid files are processed, without platform 10/30-count or media-scope filtering. The existing >1000 result projection limitation is explicitly deferred.
- A draft has one source: upload, keyword search, creator, or single post. Switching from uploads to platform collection creates a new investigation through the existing entry point.
- Unconfirmed upload drafts support add/remove/replace with existing revision and idempotency controls. Confirmed task inputs never change.
- Reuse the existing conversation Agent, resource tools and adoption rules, configure tool, confirmation, worker, ingestion, media audit, reports, and report Q&A. No parallel workflow or upload-specific Q&A engine.
- Preserve platform behavior and historical snapshots. Related proven defects may be fixed with explicit rationale and regression coverage; no unrelated refactors or new dependencies.
- Initial types: JPEG/PNG/WebP and self-contained MP4/MOV. Images: 50 MiB/40 million pixels; video: 1 GiB. Controlled validation: at most two per API process, image 30 seconds, video 300 seconds; no audit model before confirmation.
- Stable owner/session-scoped asset IDs, integrity hashes, upload idempotency, private reads, durable message references. Equal bytes do not merge distinct uploads.
- Stage frozen media into the task output directory before audit; report media must survive session-reference changes and restart.
- Uploaded materials have account/comment information marked not applicable, without relaxing platform account identity checks.
- Freeze filename/order/status mappings including failed assets in existing report coverage. Existing report Q&A must read stored OCR/ASR/visual/frame content without inventing evidence or re-analyzing.

## Steps and review gates

Every implementation step: targeted tests -> independent code-reviewer + architect -> resolve blockers -> record evidence -> next step. Review findings are implementation tasks, not permission handoffs.

1. [COMPLETE] Uploaded assets, bounded validation, authorized upload/read API, durable attachment messages/recovery. Existing text turns remain valid.
2. [COMPLETE] Upload source contracts, existing draft configuration tool and attachment mutations, resource validation, preview and frozen execution.
3. [COMPLETE] Task staging and ingestion, worker/pipeline reuse, count/scope behavior, cancellation and recovery.
4. [COMPLETE] Unified report account applicability, archived media, full frozen content and failed coverage for existing Q&A.
5. [COMPLETE] Actual investigation composer, upload states, attachment messages and draft previews; no old mock UI.
6. [COMPLETE] Integrated tests, old-mode regressions, real tiny media smoke, final independent review.

## Acceptance

Text and attachment-only/mixed turns, refresh and retries; formal/temporary rule adoption unchanged; draft revision races; post-confirm immutability; 31 mixed files processed; same-name and equal-content assets stay distinct; scoped reads; limits/invalid media/cancellation cleanup; restart and partial failures; no-author upload report; playable archived video; failed and successful same-name attachment Q&A; keyword/creator/detail/ordinary/geographic and historical snapshot regressions.

## Evidence ledger

- Initial baseline worktree clean at `026472e`; isolated implementation worktree created. No production or original baseline worktree mutations.

### Step 1 — assets and durable messages

- Implemented owner/session asset identities, isolated bounded decoding, authorized upload/list/Range reads, workspace attachment-only/mixed turns using existing message metadata and Agent, and workspace deletion cleanup.
- Independent code-reviewer: APPROVE (15 files, zero unresolved findings); independent architect: CLEAR. Review fixes distinguish decoder infrastructure failures (503) from invalid media (422), retain bounded private diagnostics, honor explicit decoder configuration, and recover crashed uploads under cross-process lifecycle locks.
- Final attachment suites: 45 passed including real MP4. Existing conversation/unified draft: 184 passed; ordinary deletion: 8 passed. Syntax checks and git diff --check passed.
- Validation gap: one existing historical deletion test cannot initialize because the two gate-frozen historical archive databases are absent locally. No fixture was fabricated or assertion relaxed. Ruff/Pyflakes/Mypy unavailable in the supplied venv.
- Architecture follow-through for Step 2: use one attachment context path including report collection branches; avoid unbounded repeated historical attachment metadata.

### Step 2 — existing draft and confirmation flow

- Added the local upload source to existing contracts/configure/resolution/preview/freeze. Formal and temporary rules keep existing adoption semantics. Only sent owner/session assets bind; source switching is rejected; ordered full-list updates preserve omitted fields; confirmation and copied rounds retain independent immutable inputs.
- Independent code-reviewer APPROVE and architect CLEAR. Review fix moves complete byte hashing outside resource/creation write locks and removes full scans from draft edits. Store transactions retain canonical metadata/stat/order checks; Step 3 must rehash staged copies before analysis.
- Final focused integration and old hash suite: 77 passed. Original conversation/single-post/resource suites: 230 passed. Resource/task-settings/geographic/frozen slice: 169 passed and 23 subtests passed. Independent architecture suite: 83 passed. Report-collection-context integration: 17 passed. Syntax and diff checks passed.
- Existing unrelated validation limitation: test_draft_owned_by_other_principal_cannot_be_bound expects DRAFT_NOT_AUTHORIZED but receives INVESTIGATION_CREATION_ERROR; executor reproduced the same result with the original HEAD service loaded in memory, then excluded that one in its 86-pass approval/frozen run. No authorization bypass was observed; no unrelated error-contract rewrite included.

### Step 3 — existing Worker and media execution

- Added immutable Job manifest persistence, task-owned verified media archives, task-local raw evidence, full-list ingestion and pre-model validation, and upload execution through existing claim/audit/result/Worker paths. Images and videos are independent subjects; platform caps/scope filtering do not truncate uploads.
- Independent code-reviewer APPROVE and architect CLEAR. Fixed review findings before approval: validate all frozen raw fields before resume/model use; ingest metadata before per-file staging; recover expired upload leases through existing analysis continuation; reset crashed claims under existing execution fences; retain user pause/stop and expose explicit resume even before first ingestion.
- Focused upload plus existing Worker/startup suite: 76 passed. Final recovery/action suite: 25 passed, including six actual Worker -> adapter -> Pipeline -> persisted-results completion cases; auditors mocked, real media bytes used. Earlier platform review/media suite: 49 passed; single-post/authority/geographic: 34 passed; ingestion/triage/limits: 55 passed. Syntax and diff checks passed.
- Existing validation limitation: five old triage pipeline tests have mocks missing author_profile_url; executor reproduced failure against HEAD pipeline code. Unrelated fixture repair excluded. Live provider calls remain untested.

### Step 4 — frozen reports and existing report Q&A

- Extended the existing verified report source to freeze full upload identity/order and failed-file coverage, actual OCR/ASR/visual/frame content, task archives, and explicit account/comment non-applicability. Existing report/detail/comment/account tools and presentation APIs reuse that frozen data; directories use actual report size, so item 31 is reachable.
- Independent code-reviewer APPROVE (25 Python files, zero unresolved findings); architect CLEAR. Review fixes preserve real pipeline chunk fields, propagate N/A through account comparisons and presentation re-projection, and remove the obsolete three-page directory ceiling without changing platform admission caps.
- Upload/report regression: 169 passed. Account/content supplemental run: 56 passed. Final paging test passed including batch defaults/limit100. Final presentation tests: 12 passed, 13 skipped because historical report database environment paths are not configured. Independent final upload/unified graph rerun: 93 passed. Syntax and diff checks passed.
- Actual PNG/MP4 archive and HTTP Range tests pass after original upload deletion. Live audit providers remain mocked. Broader old suites retain known WAL fixture failures and one fixture missing snapshot.statistics; representative baseline reproduction confirmed, no assertions relaxed.

### Step 5 — existing frontend composer and cards

- Added bounded concurrent attachment upload/retry/cancel, per-session pending files, attachment-only/mixed sends through existing turn API, saved message previews and full ordered draft manifests. Existing rule/configure/confirm/report flows remain shared. Unsent browser files require re-selection after refresh; sent attachments recover from workspace history.
- Independent code-reviewer APPROVE (20 files, zero unresolved findings) and architect CLEAR. Fixed stale preview confirmation, exact upload revision locking, deletion during pending sends, and preserved non-upload historical snapshot confirmation semantics.
- Browser regression: 86 passed after race fixes; latest recovery compatibility slice: 10 passed. Independent final upload browser run: 23 passed. Typecheck, build and diff checks passed. Narrow 390px/31-file layout verified. One existing source-string test excluded after baseline reproduction; live full chain remains Step 6.

### Step 6 — integrated acceptance and final regression

- Added backend integration with 31 actual PNG/MP4 uploads through sent attachment references, frozen drafts, actual Worker/adapter/Pipeline, persisted results, unified report publication, ProductSession creation and existing report Q&A. Both full success and one missing source pass; same-name/equal-byte files remain distinct, source deletion preserves archives, item 31 is reachable and stored OCR/ASR/frame content is readable.
- Fresh final attachment backend suite: 150 passed (40.44s). Frontend upload plus existing creation/admission/routes/structured-report suite: 94 passed (16.2s), excluding the documented baseline source-string assertion. Fresh frontend build/typecheck and git diff --check passed. Independent review lanes each reproduced both integrated cases.
- Validation boundary: the integrated backend test uses direct service calls, stubs provider readiness and the media-analysis entry point, and therefore does not prove live providers or actual auditor orchestration/fusion. Prior HTTP and browser tests cover those separate entry boundaries; no continuous live browser-to-provider acceptance was performed. No services switched, production data used, push or deployment performed.
- Final independent code-reviewer APPROVE (zero findings); architect CLEAR. Each independently reproduced the two integrated cases. No production changes were needed in Step 6.
- Existing-mode broad run: 546 passed and 1 skipped before stopping to diagnose 20 failures/13 setup errors. Of these, 31 are historical geographic experiment manifest checks: baseline `026472e` and current `scope_search_plan.py` have the same SHA256 (`ccdd155…`), while the pinned experiment expects `6931b64…`. The remaining two macOS temporary-directory failures passed when parent/subprocess used consistent `TMPDIR=/tmp` and explicit `--basetemp`. No historical manifest or assertion was changed.
- Separate remaining resource/draft/worker/platform regression: 740 passed, 12 failed (139.27s). All 12 exact failing node IDs were rerun against a pristine `git archive 026472e` and failed identically (3.10s): crawler-auth fixtures, a removed VerifyThenSuccessCrawler test import, and a fake result store missing risk_summaries_for_jobs. These are baseline validation gaps, not claimed passes. The full repository suite was not completed.
- Final artifacts: `/tmp/upload-final-all.txt`, `/tmp/upload-final-browser.txt`, `/tmp/upload-final-build.txt`, `/tmp/upload-final-regression.txt`, `/tmp/upload-final-regression-remaining.txt`, `/tmp/upload-final-baseline-failures.txt`. All six implementation/review gates complete; local-only delivery.

### Follow-up — authenticated recovery review and fixes

- Full cumulative review at `8e421ba` superseded the earlier approval: code-reviewer REQUEST CHANGES, architect BLOCK. Two confirmed HIGH defects: authenticated manual upload resume fell through to legacy Pipeline construction without upload source/owner; report retry before source freeze passed verified execution only for detail, not upload. Existing tests used disabled authentication and did not cover these paths.
- Repaired authenticated upload analysis recovery through the existing durable resume command/Worker/ExecutionAdapter and extended its existing admission fences; platform recovery branches remain unchanged. Existing report retry now receives verified upload execution. No new recovery engine or fallback path.
- The real report retry regression also exposed an existing failure-cleanup projection: completed audit Jobs become stopped after report failure. Before retrying publication, the existing retry path restores that projection only after at least one successful result, the existing Worker completion gate and frozen Run/Job verification. Pending or entirely failed analyses remain rejected; accepted_v2 terminal-task restrictions remain unchanged.
- Red-first regressions reproduced three failures before repair. The new authenticated suite has 12 passing cases: control endpoint through scheduler/Worker before first staging and after partial completion; no replay of completed files; idempotency, owner/frozen-count and admission-payload checks; cancelled/disabled/changed admission fenced before preparation; cancellation before execution; report freeze failure through retry endpoint to publication of the same generation; rejection of pending/all-failed audit results. The additional red-first compatibility case proves that a later report-stage failure still resumes the same frozen generation after live raw files are removed. Job projection repair is limited to the pre-snapshot path.
- Executor verification: 71 passed including single-post recovery; 109 passed in the collection/admission slice, with the known baseline fake-result-store missing risk_summaries_for_jobs failure. Root cumulative upload/single-post/collection/startup/admission/geographic recovery regression: 388 passed, one known baseline case deselected (278.70s). After the final frozen-report compatibility adjustment, root report/admission regression: 76 passed, the same baseline case deselected (17.07s). Compilation and diff checks passed.
- Fresh cumulative code-reviewer: APPROVE, 81 files reviewed, zero newly introduced findings; independently verified the latest 12 recovery cases, both 31-file end-to-end cases, frontend typecheck, 60 Python files parsed and cumulative diff checks. Fresh architecture review: WATCH, with no unresolved blocker introduced by this change; independently reran all 12 new cases. The two original HIGH findings and the frozen-report/live-raw compatibility regression are resolved. Combined skill verdict: COMMENT because of the inherited architecture watch item, not unconditional merge-ready approval.
- Non-blocking inherited limitation: fault injection after source-snapshot persistence but before the freeze node checkpoint reproduced `source snapshot already exists with a different hash` on retry. Freeze replay rebuilds a snapshot using a new SQLite backup digest. The relevant integration_graph.py, sqlite_snapshot.py and save_source_snapshot core paths are unchanged from 026472e; the injection was not rerun in a full pristine baseline environment. This existing snapshot/checkpoint idempotency window is recorded for separate repair, not hidden behind a new recovery engine. Live audit providers remain untested.

### Follow-up — report freeze checkpoint recovery

- User requested a clean committed baseline before repairing the inherited freeze window. Verified HEAD `45252ec` contains all preceding changes and its worktree was clean; no redundant empty commit was created.
- Scope: extend the existing IntegrationReportGraph freeze node to validate and reuse an already persisted immutable snapshot; retain its original task identity, manifest, warnings and payload hashes. Reuse existing LangGraph checkpoint replay and ReportStore completeness validation rather than adding recovery states or replacing report generations.
- New snapshot manifest and payload writes must commit atomically through the existing fenced store connection. A failed write rolls back; retry can freeze again. Existing incomplete or corrupted historical snapshots fail closed without silently replacing their evidence.
- Red-first verification covers the authenticated upload retry endpoint through scheduler/runtime at the post-persistence/pre-checkpoint window, with and without live raw files; ordinary platform report recovery, transactional rollback and corrupted/cross-task snapshot rejection are also required. Independent code and architecture reviews follow implementation.
- Implemented in the existing freeze node and ReportStore: persisted snapshot replay performs the existing full payload/hash validation and checks task/run/version binding; new manifest, version pointer and payloads share one fenced transaction and one payload SQL implementation. Original generation routing and manifest-only/standalone payload writer contracts remain intact. No rule, draft, collection, filtering or admission-policy changes.
- Red/green evidence: both added authenticated checkpoint-window cases failed on 45252ec (hash conflict with live raw files, missing file after removal), then passed; the seven new store/platform recovery cases also went from failing to passing. Root final report regression: 220 passed and 5 subtests passed (43.34s), covering new recovery, uploads, old single-post/pass/unified reports, correction safety, SQLite snapshots, collection recovery and geographic report projections. Compilation and diff checks passed. Ruff is unavailable in the supplied environment.
- Independent review: code-reviewer APPROVE (5 files, zero findings; 13 freeze cases and 3 commit-fencing cases passed), architect CLEAR (7 new freeze and 3 fencing cases passed; additional pre-commit claim replacement and cancellation fault injections both raised LeaseLostError and left no snapshot, payloads, version pointer or cache). Combined verdict APPROVE for this scoped repair; the preceding WATCH for the post-persistence/pre-checkpoint window is resolved. This is not a migration of already incomplete historical snapshots or a rewrite of other manifest-only/correction write contracts. No live provider calls, push, deployment or service switch performed.
