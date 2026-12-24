from __future__ import annotations

from contextlib import closing, nullcontext
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from backend.task_admission.execution import collection_recovery_protocol
from backend.audit_agent.config import settings
from backend.audit_agent.search_terms_cap import cap_search_terms
from backend.rulesets.contracts import RuleSetContent
from backend.rulesets.compiler import content_hash as ruleset_content_hash
from .approval import UseRuleSetProposalInput, reject, resolve_approval
from . import draft_operations

RESOURCE_SAVE_TOOLS = frozenset({'save_resource', 'save_draft_ruleset', 'save_draft_lexicon'})

from .contracts import (
    ConfirmationResolution,
    ConfirmationResolutionV3,
    ConfirmedConfigurationSnapshotV3,
    ConfirmedConfigurationSnapshotV4,
    ConfirmedConfigurationSnapshotV5,
    DraftConfiguration,
    DraftStatus,
    InvestigationConfiguration,
    InvestigationDraft,
    InvestigationDraftConfiguration,
    TemporaryRuleSetJudgement,
    InvestigationRun,
    ReportGenerationBinding,
    RunStatus,
    TemporaryRuleSetProposal,
    parse_draft_configuration,
)
from .errors import (
    ConfigurationValidationError,
    ConfirmationRequiredError,
    DraftAlreadyConfirmedError,
    DraftNotFoundError,
    DraftRevisionConflictError,
    IdempotencyConflictError,
    InvalidStateTransitionError,
    LeaseLostError,
    PrincipalAccessDeniedError,
    ProposalNotFoundError,
    ProposalVersionConflictError,
    RunNotFoundError,
)
from .principal import LOCAL_PRINCIPAL_ID


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class InvestigationCreationStore:
    """Durable M3 facts, ownership boundaries, leases, and fencing state."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        clock: Callable[[], datetime] = utc_now,
        account_db: Path | None = None,
    ) -> None:
        self.db_path = (
            db_path or (settings.data_dir / "investigation_creation.sqlite3")
        ).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._init_db()
        from backend.task_admission.store import AdmissionStore
        self.admission = AdmissionStore(
            self.db_path,
            account_db=account_db or self.db_path,
            clock=self.clock,
        )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        if settings.app_auth_mode == "required" and settings.app_auth_db.resolve() != self.db_path:
            connection.execute("ATTACH DATABASE ? AS admission_auth", (str(settings.app_auth_db.resolve()),))
        return connection

    def _init_db(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS investigation_drafts (
                    id TEXT PRIMARY KEY,
                    owner_principal TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('DRAFT', 'QUEUED')),
                    current_revision INTEGER NOT NULL CHECK(current_revision >= 1),
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    configuration_json TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    confirmed_revision INTEGER,
                    confirmed_by TEXT NOT NULL DEFAULT '',
                    confirmed_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ruleset_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK(version >= 1),
                    content_hash TEXT NOT NULL,
                    content_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ruleset_proposal_approvals (
                    approval_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    approving_user_turn_id TEXT NOT NULL,
                    approving_user_message_id TEXT NOT NULL,
                    presentation_assistant_message_id TEXT NOT NULL,
                    proposal_id TEXT NOT NULL,
                    proposal_version INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    draft_id TEXT NOT NULL REFERENCES investigation_drafts(id),
                    draft_revision INTEGER NOT NULL,
                    approved_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS investigation_draft_revisions (
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK(revision >= 1),
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    configuration_json TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(draft_id, revision),
                    FOREIGN KEY(draft_id) REFERENCES investigation_drafts(id)
                );

                CREATE TABLE IF NOT EXISTS investigation_region_selections (
                    principal TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    draft_id TEXT NOT NULL REFERENCES investigation_drafts(id),
                    expected_revision INTEGER NOT NULL,
                    committed_revision INTEGER NOT NULL,
                    target_text TEXT NOT NULL,
                    region_code TEXT NOT NULL,
                    catalog_version TEXT NOT NULL,
                    conversation_sequence INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    clarification_json TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(principal, session_id, operation_id)
                );
                CREATE INDEX IF NOT EXISTS idx_region_selection_draft
                    ON investigation_region_selections(draft_id, committed_revision);

                CREATE TABLE IF NOT EXISTS investigation_runs (
                    id TEXT PRIMARY KEY,
                    owner_principal TEXT NOT NULL,
                    draft_id TEXT NOT NULL,
                    draft_revision INTEGER NOT NULL CHECK(draft_revision >= 1),
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN (
                        'QUEUED', 'RUNNING', 'AUDIT_COMPLETED', 'REPORT_GENERATING',
                        'PUBLISHED', 'FAILED', 'INTERRUPTED'
                    )),
                    confirmed_configuration_json TEXT NOT NULL,
                    confirmed_by TEXT NOT NULL,
                    confirmed_at TEXT NOT NULL,
                    job_id TEXT NOT NULL DEFAULT '',
                    pipeline_started_at TEXT NOT NULL DEFAULT '',
                    pipeline_returned_at TEXT NOT NULL DEFAULT '',
                    report_version_id TEXT NOT NULL DEFAULT '',
                    report_session_id TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    claimed_by TEXT NOT NULL DEFAULT '',
                    claim_token TEXT NOT NULL DEFAULT '',
                    claimed_at TEXT NOT NULL DEFAULT '',
                    heartbeat_at TEXT NOT NULL DEFAULT '',
                    recovery_required INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(draft_id, draft_revision),
                    FOREIGN KEY(draft_id, draft_revision)
                        REFERENCES investigation_draft_revisions(draft_id, revision)
                );

                CREATE TABLE IF NOT EXISTS investigation_resume_commands (
                    request_key TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES investigation_runs(id),
                    action TEXT NOT NULL,
                    analyze_limit INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued',
                    created_at TEXT NOT NULL,
                    cancel_action TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS investigation_run_execution_holds (
                    run_id TEXT PRIMARY KEY REFERENCES investigation_runs(id),
                    source_name TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS investigation_run_idempotency_keys (
                    idempotency_key TEXT PRIMARY KEY,
                    principal TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    draft_id TEXT NOT NULL,
                    draft_revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES investigation_runs(id)
                );

                CREATE TABLE IF NOT EXISTS investigation_report_generation_bindings (
                    run_id TEXT PRIMARY KEY,
                    generation_key TEXT NOT NULL UNIQUE,
                    r31_run_id TEXT NOT NULL DEFAULT '',
                    report_version_id TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL CHECK(state IN ('RESERVED', 'STARTED', 'PUBLISHED')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES investigation_runs(id)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_m3_r31_generation_binding
                ON investigation_report_generation_bindings(r31_run_id)
                WHERE r31_run_id <> '';

                CREATE INDEX IF NOT EXISTS idx_investigation_runs_status
                ON investigation_runs(status, created_at, id);

                CREATE TABLE IF NOT EXISTS investigation_creation_tool_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    tool_call_id TEXT NOT NULL,
                    principal TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_fingerprint TEXT NOT NULL,
                    is_mutation INTEGER NOT NULL CHECK(is_mutation IN (0, 1)),
                    status TEXT NOT NULL CHECK(status IN ('STARTED', 'SUCCEEDED', 'FAILED')),
                    response_json TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(session_id, turn_id, tool_call_id)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_creation_turn_mutation_tool
                ON investigation_creation_tool_receipts(session_id, turn_id, tool_name)
                WHERE is_mutation = 1 AND tool_name NOT IN ('create_lexicon_edit','open_resource_edit','update_resource_edit','save_resource');

                CREATE TABLE IF NOT EXISTS ruleset_proposal_conversation_bindings (
                    receipt_id TEXT PRIMARY KEY REFERENCES investigation_creation_tool_receipts(receipt_id),
                    application_turn_id TEXT NOT NULL
                );
                """
            )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            index = connection.execute("SELECT sql FROM sqlite_master WHERE name='uq_creation_turn_mutation_tool'").fetchone()
            if index and 'NOT IN' not in index[0]:
                connection.execute('DROP INDEX uq_creation_turn_mutation_tool')
                connection.execute("CREATE UNIQUE INDEX uq_creation_turn_mutation_tool ON investigation_creation_tool_receipts(session_id,turn_id,tool_name) WHERE is_mutation=1 AND tool_name NOT IN ('create_lexicon_edit','open_resource_edit','update_resource_edit','save_resource')")
            draft_operations.initialize(connection)
            # Failed authoring attempts may be corrected once; successful rule
            # creation remains unique per turn in both the store and database.
            connection.execute('''CREATE UNIQUE INDEX IF NOT EXISTS uq_creation_ruleset_success
                ON investigation_creation_tool_receipts(session_id,turn_id,tool_name)
                WHERE is_mutation=1 AND tool_name='create_ruleset_proposal' AND status='SUCCEEDED' ''')
            from backend.resource_management.selections import initialize as initialize_selections
            initialize_selections(connection)
            from backend.resource_management.ruleset_refs import initialize as initialize_ruleset_refs
            initialize_ruleset_refs(connection)
            connection.execute("CREATE TABLE IF NOT EXISTS resource_edit_history (edit_id TEXT NOT NULL,version INTEGER NOT NULL,content_json TEXT NOT NULL,PRIMARY KEY(edit_id,version))")
            connection.execute("INSERT OR IGNORE INTO resource_edit_history SELECT proposal_id,version,content_json FROM ruleset_proposals")
        # Serialize additive upgrades so concurrent process initialization cannot
        # both observe and alter the same missing column.
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_column(connection, "investigation_resume_commands", "cancel_action", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "investigation_creation_tool_receipts", "save_arguments_json", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "investigation_creation_tool_receipts", "committed_draft_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "investigation_creation_tool_receipts", "committed_draft_revision", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(connection, "investigation_creation_tool_receipts", "recovered_response_json", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "investigation_creation_tool_receipts", "committed_proposal_snapshot_json", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "ruleset_proposal_approvals", "presentation_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "ruleset_proposal_approvals", "tool_call_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "ruleset_proposal_approvals", "runtime_turn_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(
                connection,
                "investigation_drafts",
                "owner_principal",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection,
                "investigation_runs",
                "owner_principal",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection,
                "investigation_runs",
                "pipeline_started_at",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection,
                "investigation_runs",
                "pipeline_returned_at",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection,
                "investigation_runs",
                "recovery_required",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(connection, "investigation_region_selections",
                                "clarification_json", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(
                connection,
                "investigation_run_idempotency_keys",
                "principal",
                "TEXT NOT NULL DEFAULT ''",
            )
            self._ensure_column(
                connection,
                "investigation_run_idempotency_keys",
                "request_fingerprint",
                "TEXT NOT NULL DEFAULT ''",
            )
            connection.execute(
                """
                UPDATE investigation_drafts
                SET owner_principal = ?
                WHERE owner_principal = ''
                """,
                (LOCAL_PRINCIPAL_ID,),
            )
            connection.execute(
                """
                UPDATE investigation_runs
                SET owner_principal = ?
                WHERE owner_principal = ''
                """,
                (LOCAL_PRINCIPAL_ID,),
            )
            connection.execute(
                """
                UPDATE investigation_run_idempotency_keys
                SET principal = COALESCE((
                    SELECT owner_principal FROM investigation_runs
                    WHERE investigation_runs.id = investigation_run_idempotency_keys.run_id
                ), '')
                WHERE principal = ''
                """
            )
            legacy_keys = connection.execute(
                """
                SELECT idempotency_key, principal, draft_id, draft_revision
                FROM investigation_run_idempotency_keys
                WHERE request_fingerprint = ''
                """
            ).fetchall()
            for key in legacy_keys:
                fingerprint = self.confirmation_fingerprint(
                    principal=str(key["principal"]),
                    draft_id=str(key["draft_id"]),
                    expected_revision=int(key["draft_revision"]),
                    confirmed=True,
                )
                connection.execute(
                    """
                    UPDATE investigation_run_idempotency_keys
                    SET request_fingerprint = ? WHERE idempotency_key = ?
                    """,
                    (fingerprint, str(key["idempotency_key"])),
                )
        with self._connect() as connection:
            self._ensure_audit_completed_status(connection)

    @staticmethod
    def _ensure_audit_completed_status(connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'investigation_runs'"
        ).fetchone()
        if row is None or "AUDIT_COMPLETED" in str(row["sql"] or ""):
            return
        columns = (
            "id, owner_principal, draft_id, draft_revision, idempotency_key, status, "
            "confirmed_configuration_json, confirmed_by, confirmed_at, job_id, "
            "pipeline_started_at, pipeline_returned_at, report_version_id, "
            "report_session_id, error_code, error_message, claimed_by, claim_token, "
            "claimed_at, heartbeat_at, recovery_required, created_at, updated_at, "
            "started_at, completed_at"
        )
        connection.commit()
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.executescript(
                f"""
                BEGIN IMMEDIATE;
                CREATE TABLE investigation_runs_audit_completed (
                    id TEXT PRIMARY KEY,
                    owner_principal TEXT NOT NULL,
                    draft_id TEXT NOT NULL,
                    draft_revision INTEGER NOT NULL CHECK(draft_revision >= 1),
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN (
                        'QUEUED', 'RUNNING', 'AUDIT_COMPLETED', 'REPORT_GENERATING',
                        'PUBLISHED', 'FAILED', 'INTERRUPTED'
                    )),
                    confirmed_configuration_json TEXT NOT NULL,
                    confirmed_by TEXT NOT NULL,
                    confirmed_at TEXT NOT NULL,
                    job_id TEXT NOT NULL DEFAULT '',
                    pipeline_started_at TEXT NOT NULL DEFAULT '',
                    pipeline_returned_at TEXT NOT NULL DEFAULT '',
                    report_version_id TEXT NOT NULL DEFAULT '',
                    report_session_id TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    claimed_by TEXT NOT NULL DEFAULT '',
                    claim_token TEXT NOT NULL DEFAULT '',
                    claimed_at TEXT NOT NULL DEFAULT '',
                    heartbeat_at TEXT NOT NULL DEFAULT '',
                    recovery_required INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(draft_id, draft_revision),
                    FOREIGN KEY(draft_id, draft_revision)
                        REFERENCES investigation_draft_revisions(draft_id, revision)
                );
                INSERT INTO investigation_runs_audit_completed ({columns})
                SELECT {columns} FROM investigation_runs;
                DROP TABLE investigation_runs;
                ALTER TABLE investigation_runs_audit_completed RENAME TO investigation_runs;
                CREATE INDEX idx_investigation_runs_status
                ON investigation_runs(status, created_at, id);
                COMMIT;
                """
            )
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        definition: str,
    ) -> None:
        columns = {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @staticmethod
    def tool_arguments_fingerprint(arguments: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(
                arguments,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

    def successful_tool_execution_response(
        self, *, session_id: str, turn_id: str, tool_call_id: str,
        principal: str, tool_name: str, arguments: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Read an exact terminal success without claiming or rebinding it."""
        with self._connect() as connection:
            row = connection.execute(
                """SELECT response_json FROM investigation_creation_tool_receipts
                   WHERE session_id=? AND turn_id=? AND tool_call_id=?
                     AND principal=? AND tool_name=? AND arguments_fingerprint=?
                     AND is_mutation=1 AND status='SUCCEEDED'""",
                (session_id, turn_id, tool_call_id, principal, tool_name,
                 self.tool_arguments_fingerprint(arguments)),
            ).fetchone()
        if row is None or not row['response_json']:
            return None
        response = json.loads(row['response_json'])
        return response if isinstance(response, dict) and response.get('status') == 'ok' else None

    def begin_tool_execution(
        self,
        *,
        session_id: str,
        turn_id: str,
        tool_call_id: str,
        principal: str,
        tool_name: str,
        arguments: dict[str, Any],
        is_mutation: bool,
        application_turn_id: str = "",
    ) -> dict[str, Any]:
        identity = {
            "session_id": str(session_id or "").strip(),
            "turn_id": str(turn_id or "").strip(),
            "tool_call_id": str(tool_call_id or "").strip(),
            "principal": str(principal or "").strip(),
            "tool_name": str(tool_name or "").strip(),
        }
        if not all(identity.values()):
            raise IdempotencyConflictError(
                "durable tool execution identity is required",
                code="TOOL_EXECUTION_IDENTITY_REQUIRED",
            )
        if is_mutation and draft_operations.is_creation(tool_name, arguments):
            return draft_operations.begin(self, identity, arguments, application_turn_id)
        fingerprint = self.tool_arguments_fingerprint(arguments)
        now = self.clock().isoformat()
        receipt_id = f"creation-tool-receipt:{uuid4().hex}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM investigation_creation_tool_receipts
                WHERE session_id = ? AND turn_id = ? AND tool_call_id = ?
                """,
                (identity["session_id"], identity["turn_id"], identity["tool_call_id"]),
            ).fetchone()
            from . import generation_attempts
            generation_retry_remaining = None
            if row is None and is_mutation and tool_name in generation_attempts.TOOLS:
                prior = connection.execute(
                    '''SELECT * FROM investigation_creation_tool_receipts
                       WHERE session_id=? AND turn_id=? AND tool_name=? AND is_mutation=1 ORDER BY rowid''',
                    (identity['session_id'], identity['turn_id'], tool_name),
                ).fetchall()
                if any(item['principal'] != identity['principal'] for item in prior):
                    raise IdempotencyConflictError('tool execution principal changed')
                row = generation_attempts.prior_receipt(prior, tool_name=tool_name,
                    arguments=arguments, fingerprint=fingerprint)
                if isinstance(arguments.get('generation_request'), dict):
                    generation_retry_remaining = max(0, 1 - sum(generation_attempts.is_generation(item) for item in prior))
            elif row is None and is_mutation and tool_name not in {"open_resource_edit", "update_resource_edit", "save_resource", "configure_investigation_draft"}:
                row = connection.execute(
                    """
                    SELECT * FROM investigation_creation_tool_receipts
                    WHERE session_id = ? AND turn_id = ? AND tool_name = ?
                      AND is_mutation = 1
                      AND receipt_id NOT IN (SELECT receipt_id FROM draft_creation_attempts)
                    """,
                    (identity["session_id"], identity["turn_id"], identity["tool_name"]),
                ).fetchone()
            if row is not None:
                if (
                    str(row["principal"]) != identity["principal"]
                    or str(row["tool_name"]) != identity["tool_name"]
                    or str(row["arguments_fingerprint"]) != fingerprint
                ):
                    raise IdempotencyConflictError(
                        "tool execution identity was reused with different input"
                    )
                response_json = str(row["response_json"] or "")
                if application_turn_id:
                    self._bind_proposal_conversation(connection, str(row["receipt_id"]), application_turn_id)
                return {
                    "receipt_id": str(row["receipt_id"]),
                    "status": str(row["status"]),
                    "response": json.loads(row["recovered_response_json"] or response_json) if (row["recovered_response_json"] or response_json) else None,
                    "replay": True,
                }
            connection.execute(
                """
                INSERT INTO investigation_creation_tool_receipts (
                    receipt_id, session_id, turn_id, tool_call_id, principal,
                    tool_name, arguments_fingerprint, is_mutation, status, created_at, save_arguments_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'STARTED', ?, ?)
                """,
                (
                    receipt_id,
                    identity["session_id"],
                    identity["turn_id"],
                    identity["tool_call_id"],
                    identity["principal"],
                    identity["tool_name"],
                    fingerprint,
                    int(is_mutation),
                    now,
                    json.dumps(arguments, ensure_ascii=False, sort_keys=True)
                    if tool_name in RESOURCE_SAVE_TOOLS or tool_name in generation_attempts.TOOLS else '',
                ),
            )
            if application_turn_id:
                self._bind_proposal_conversation(connection, receipt_id, application_turn_id)
        return {
            "receipt_id": receipt_id,
            "status": "STARTED",
            "response": None,
            "replay": False,
            "generation_retry_remaining": generation_retry_remaining,
        }

    def complete_tool_execution(
        self,
        receipt_id: str,
        *,
        response: dict[str, Any],
        succeeded: bool,
    ) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            is_create_attempt = connection.execute(
                'SELECT 1 FROM draft_creation_attempts WHERE receipt_id=?', (receipt_id,)
            ).fetchone()
            if is_create_attempt:
                draft_operations.finish(connection, receipt_id, response)
                existing = connection.execute(
                    'SELECT status FROM investigation_creation_tool_receipts WHERE receipt_id=?',
                    (receipt_id,),
                ).fetchone()
                if existing['status'] != 'STARTED':
                    # Rebuilding a committed draft's response must not overwrite
                    # the original terminal attempt history.
                    return
            updated = connection.execute(
                """
                UPDATE investigation_creation_tool_receipts
                SET status = ?, response_json = ?, completed_at = ?
                WHERE receipt_id = ? AND status = 'STARTED'
                """,
                (
                    "SUCCEEDED" if succeeded else "FAILED",
                    json.dumps(response, ensure_ascii=False, sort_keys=True),
                    self.clock().isoformat(),
                    receipt_id,
                ),
            ).rowcount
        if not updated:
            raise IdempotencyConflictError(
                "tool execution receipt is no longer writable"
            )

    @staticmethod
    def _bind_proposal_conversation(connection: sqlite3.Connection, receipt_id: str, turn_id: str) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO ruleset_proposal_conversation_bindings VALUES (?, ?)",
            (receipt_id, turn_id),
        )
        bound = connection.execute(
            "SELECT application_turn_id FROM ruleset_proposal_conversation_bindings WHERE receipt_id = ?",
            (receipt_id,),
        ).fetchone()
        if bound["application_turn_id"] != turn_id:
            raise IdempotencyConflictError("Proposal receipt belongs to a different conversation turn")

    def adoption_turn_ids(self, session_id: str, principal: str) -> tuple[str, ...]:
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT DISTINCT b.application_turn_id FROM ruleset_proposal_conversation_bindings b
                JOIN investigation_creation_tool_receipts r ON r.receipt_id=b.receipt_id
                LEFT JOIN draft_creation_attempts a ON a.receipt_id=r.receipt_id
                LEFT JOIN draft_creation_operations o ON o.id=a.operation_id
                WHERE r.session_id=? AND r.principal=? AND r.is_mutation=1
                  AND r.tool_name IN ('use_ruleset_proposal','configure_investigation_draft')
                  AND (r.status='SUCCEEDED' OR r.recovered_response_json<>''
                       OR (o.state='CREATED' AND o.active_receipt_id=r.receipt_id AND o.result_json<>''))
            """, (session_id, principal))
            return tuple(row[0] for row in rows)

    def successful_adoption_results(self, *, session_id: str, turn_id: str,
                                    principal: str) -> list[dict[str, Any]]:
        """Read adoption outcomes from Application receipts, never runtime text."""
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT r.*,
                       CASE WHEN r.status='SUCCEEDED' THEN r.response_json WHEN r.recovered_response_json<>'' THEN r.recovered_response_json ELSE o.result_json END AS effective_response_json
                   FROM investigation_creation_tool_receipts r
                   LEFT JOIN draft_creation_attempts a ON a.receipt_id=r.receipt_id
                   LEFT JOIN draft_creation_operations o ON o.id=a.operation_id
                   JOIN ruleset_proposal_conversation_bindings b ON b.receipt_id=r.receipt_id
                   WHERE r.session_id=? AND b.application_turn_id=? AND r.principal=?
                     AND r.tool_name IN ('use_ruleset_proposal','configure_investigation_draft') AND r.is_mutation=1
                     AND (r.status='SUCCEEDED' OR r.recovered_response_json<>'' OR
                          (o.state='CREATED' AND o.active_receipt_id=r.receipt_id AND o.result_json<>'')) ORDER BY r.rowid""",
                (session_id, turn_id, principal),
            ).fetchall()
            results = []
            for row in rows:
                if not row["turn_id"] or not row["tool_call_id"] or not row["arguments_fingerprint"]:
                    raise RuntimeError("Adoption receipt execution identity is incomplete")
                envelope = json.loads(row["effective_response_json"])
                if not isinstance(envelope, dict) or envelope.get("status") != "ok":
                    raise RuntimeError("Successful adoption receipt has an invalid response")
                data = envelope["data"]
                recorded = data["draft"]
                owned = self._owned_draft_row(connection, recorded["id"], principal)
                revision = connection.execute(
                    "SELECT * FROM investigation_draft_revisions WHERE draft_id=? AND revision=?",
                    (owned["id"], recorded["current_revision"]),
                ).fetchone()
                from .public_projection import public_configuration
                if (revision is None or revision["title"] != recorded["title"]
                        or revision["objective"] != recorded["objective"]
                        or public_configuration(json.loads(revision["configuration_json"]))
                        != recorded["configuration"]):
                    raise RuntimeError("Adoption receipt does not match the durable Draft revision")
                judgement = recorded["configuration"]["judgement"]
                if row['tool_name'] == 'configure_investigation_draft' and judgement.get('strategy') == 'existing_ruleset':
                    results.append(data)
                    continue
                # An existing binding may be returned by a no-op. Its audit need
                # not belong to this call or to the current title/Recall revision.
                binding = connection.execute(
                    """SELECT 1 FROM ruleset_proposal_approvals WHERE session_id=? AND draft_id=?
                       AND proposal_id=? AND proposal_version=? AND content_hash=?
                       AND draft_revision<=? LIMIT 1""",
                    (session_id, owned["id"], judgement["proposal_id"], judgement["proposal_version"],
                     judgement["content_hash"], recorded["current_revision"]),
                ).fetchone()
                if judgement.get("strategy") != "temporary_ruleset" or binding is None:
                    raise RuntimeError("Adoption receipt has no matching durable binding")
                results.append(data)
        return results

    def conversation_resource_save_receipts(self, *, session_id: str, turn_id: str, principal: str) -> list[dict]:
        """Locate saves, including those whose outer log missed the commit.

        These are request identities, not proof of success. The resource DB's
        atomic save receipt must still be checked; never execute a save here.
        """
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT r.* FROM investigation_creation_tool_receipts r
                   JOIN ruleset_proposal_conversation_bindings b ON b.receipt_id=r.receipt_id
                   WHERE r.session_id=? AND b.application_turn_id=? AND r.principal=?
                     AND r.tool_name IN ('save_resource','save_draft_ruleset','save_draft_lexicon')
                   ORDER BY r.rowid""", (session_id, turn_id, principal),
            ).fetchall()
        return [dict(row) for row in rows]

    def successful_conversation_tool_receipts(
        self,
        *,
        session_id: str,
        turn_id: str,
        principal: str,
        mutations_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Return successful tool results bound to one public conversation Turn.

        A model Turn can fail after an Application mutation has committed.  The
        durable receipt and its conversation binding are the authoritative
        checkpoint for that partial success; model prose and failed transcripts
        are deliberately not used here.
        """

        mutation_filter = "AND r.is_mutation=1" if mutations_only else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT r.receipt_id, r.tool_call_id, r.tool_name,
                           r.arguments_fingerprint,
                           CASE WHEN r.status='SUCCEEDED' THEN r.response_json WHEN r.recovered_response_json<>'' THEN r.recovered_response_json ELSE o.result_json END AS effective_response_json
                    FROM investigation_creation_tool_receipts r
                    LEFT JOIN draft_creation_attempts a ON a.receipt_id=r.receipt_id
                    LEFT JOIN draft_creation_operations o ON o.id=a.operation_id
                    JOIN ruleset_proposal_conversation_bindings b
                      ON b.receipt_id=r.receipt_id
                    WHERE r.session_id=? AND b.application_turn_id=?
                      AND r.principal=? AND (r.status='SUCCEEDED' OR r.recovered_response_json<>'' OR
                          (o.state='CREATED' AND o.active_receipt_id=r.receipt_id AND o.result_json<>''))
                      {mutation_filter}
                    ORDER BY r.rowid""",
                (session_id, turn_id, principal),
            ).fetchall()
        receipts: list[dict[str, Any]] = []
        for row in rows:
            if not row["tool_call_id"] or not row["arguments_fingerprint"]:
                raise RuntimeError("Successful tool receipt execution identity is incomplete")
            response = json.loads(str(row["effective_response_json"] or ""))
            if (
                not isinstance(response, dict)
                or response.get("status") != "ok"
                or not isinstance(response.get("data"), dict)
            ):
                raise RuntimeError("Successful tool receipt has an invalid response")
            receipts.append(
                {
                    "receipt_id": str(row["receipt_id"]),
                    "tool_call_id": str(row["tool_call_id"]),
                    "tool_name": str(row["tool_name"]),
                    "response": response,
                }
            )
        return receipts

    def proposal_presentation_snapshots(self, *, session_id: str, turn_id: str) -> list[dict[str, Any]]:
        # Only durable successful Application receipts may select snapshots for display.
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT CASE WHEN r.recovered_response_json<>'' THEN r.recovered_response_json
                               ELSE r.response_json END AS response_json
                   FROM investigation_creation_tool_receipts r
                   JOIN ruleset_proposal_conversation_bindings b ON b.receipt_id = r.receipt_id
                   WHERE r.session_id = ? AND b.application_turn_id = ?
                     AND (r.status = 'SUCCEEDED' OR r.recovered_response_json<>'')
                     AND r.tool_name IN ('create_ruleset_proposal', 'update_ruleset_proposal', 'get_ruleset_proposal', 'open_resource_edit', 'update_resource_edit', 'get_resource_edit')
                   ORDER BY r.rowid""", (session_id, turn_id),
            ).fetchall()
            latest = {}
            for row in rows:
                data = json.loads(row["response_json"])["data"]
                if 'edit_id' in data:
                    if data.get('kind') != 'ruleset':
                        continue
                    data = data['proposal_snapshot']
                recorded = TemporaryRuleSetProposal.model_validate(data)
                latest[recorded.proposal_id] = recorded
            snapshots = []
            for recorded in latest.values():
                current = self._owned_proposal(connection, recorded.proposal_id, session_id)
                # Do not silently replace a tool's version with a later unseen version.
                if current.version != recorded.version or current.content_hash != recorded.content_hash:
                    raise ProposalVersionConflictError("Proposal changed before presentation")
                snapshot = current.model_dump(mode="json")
                if snapshot not in snapshots:
                    snapshots.append(snapshot)
            return snapshots

    def create_ruleset_proposal(
        self, *, session_id: str, content: RuleSetContent, content_hash: str,
        connection: sqlite3.Connection | None = None,
        mutation_receipt: str | None = None, principal: str = '',
    ) -> TemporaryRuleSetProposal:
        proposal_id = f"ruleset-proposal:{uuid4().hex}"
        now = self._now_text()
        with (nullcontext(connection) if connection is not None else self._connect()) as connection:
            connection.execute(
                "INSERT INTO ruleset_proposals VALUES (?, ?, 1, ?, ?, ?, ?)",
                (proposal_id, session_id, content_hash,
                 self._json(content.model_dump(mode="json")), now, now),
            )
            row = connection.execute('SELECT version,content_json FROM ruleset_proposals WHERE proposal_id=? AND session_id=?', (proposal_id,session_id)).fetchone()
            if row:
                connection.execute('INSERT OR IGNORE INTO resource_edit_history VALUES (?,?,?)', (proposal_id,row['version'],row['content_json']))
            proposal = self._owned_proposal(connection, proposal_id, session_id)
            if mutation_receipt:
                self._bind_proposal_write(connection, mutation_receipt, principal, proposal, 'create_ruleset_proposal')
            return proposal

    def get_ruleset_proposal(self, proposal_id: str, *, session_id: str) -> TemporaryRuleSetProposal:
        with self._connect() as connection:
            return self._owned_proposal(connection, proposal_id, session_id)

    def update_ruleset_proposal(
        self, proposal_id: str, *, session_id: str, expected_version: int,
        content: RuleSetContent, content_hash: str,
        mutation_receipt: str | None = None, principal: str = '',
    ) -> TemporaryRuleSetProposal:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._owned_proposal(connection, proposal_id, session_id)
            self.check_proposal_version(current, expected_version)
            if current.content_hash == content_hash:
                if mutation_receipt:
                    self._bind_proposal_write(connection, mutation_receipt, principal, current, 'update_ruleset_proposal')
                return current
            connection.execute(
                """UPDATE ruleset_proposals
                   SET version = version + 1, content_hash = ?, content_json = ?, updated_at = ?
                   WHERE proposal_id = ? AND session_id = ? AND version = ?""",
                (content_hash, self._json(content.model_dump(mode="json")), self._now_text(),
                 proposal_id, session_id, expected_version),
            )
            row = connection.execute('SELECT version,content_json FROM ruleset_proposals WHERE proposal_id=? AND session_id=?', (proposal_id,session_id)).fetchone()
            if row:
                connection.execute('INSERT OR IGNORE INTO resource_edit_history VALUES (?,?,?)', (proposal_id,row['version'],row['content_json']))
            proposal = self._owned_proposal(connection, proposal_id, session_id)
            if mutation_receipt:
                self._bind_proposal_write(connection, mutation_receipt, principal, proposal, 'update_ruleset_proposal')
            return proposal

    @staticmethod
    def _bind_proposal_write(connection, receipt_id, principal, proposal, tool_name):
        # The content and this recovery anchor commit together. A failed view
        # must never make an already committed generation look safe to repeat.
        changed = connection.execute('''UPDATE investigation_creation_tool_receipts
            SET committed_proposal_snapshot_json=?
            WHERE receipt_id=? AND principal=? AND session_id=? AND tool_name=?
              AND status='STARTED' AND committed_proposal_snapshot_json='' ''',
            (InvestigationCreationStore._json(proposal.model_dump(mode='json')),
             receipt_id, principal, proposal.session_id, tool_name)).rowcount
        if changed != 1:
            raise IdempotencyConflictError('Proposal write no longer owns the execution receipt')

    def committed_proposal_write(self, receipt_id, principal):
        with self._connect() as conn:
            row = conn.execute('''SELECT committed_proposal_snapshot_json
                FROM investigation_creation_tool_receipts WHERE receipt_id=? AND principal=?
                  AND tool_name IN ('create_ruleset_proposal','update_ruleset_proposal')''',
                (receipt_id, principal)).fetchone()
        return (TemporaryRuleSetProposal.model_validate_json(row[0])
                if row and row[0] else None)

    def recover_proposal_write(self, receipt_id, principal, *, session_id):
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('''SELECT status, response_json, recovered_response_json,
                                         committed_proposal_snapshot_json
                FROM investigation_creation_tool_receipts
                WHERE receipt_id=? AND principal=? AND session_id=?
                  AND committed_proposal_snapshot_json<>''
                  AND tool_name IN ('create_ruleset_proposal','update_ruleset_proposal')''',
                (receipt_id, principal.id, session_id)).fetchone()
            if row is None:
                raise IdempotencyConflictError('No committed proposal snapshot for this recovery')
            # The original writer or another recovery may have finished after
            # begin_tool_execution returned STARTED. Replay its exact success.
            if row['recovered_response_json']:
                return json.loads(row['recovered_response_json'])
            if row['status'] == 'SUCCEEDED':
                return json.loads(row['response_json'])
            snapshot = TemporaryRuleSetProposal.model_validate_json(row['committed_proposal_snapshot_json'])
            current = self._owned_proposal(conn, snapshot.proposal_id, snapshot.session_id)
            if current.version != snapshot.version or current.content_hash != snapshot.content_hash:
                raise IdempotencyConflictError('规则修改已提交，之后又有更新；请读取当前稿，不要重复生成或修改。',
                    code='PROPOSAL_WRITE_SUPERSEDED')
            from backend.resource_management.ruleset_refs import proposal_view
            response = {'status': 'ok', 'data': proposal_view(
                self, snapshot, principal=principal, session_id=session_id, connection=conn)}
            # Preserve the original failed attempt; presentation and history
            # readers use this verified recovery response as the effective view.
            conn.execute('''UPDATE investigation_creation_tool_receipts
                SET recovered_response_json=? WHERE receipt_id=?''', (self._json(response), receipt_id))
        return response

    @staticmethod
    def check_proposal_version(current: TemporaryRuleSetProposal, expected_version: int) -> None:
        if current.version != expected_version:
            raise ProposalVersionConflictError(
                "Proposal version is stale; read the current Proposal before editing.",
                details={"proposal_id": current.proposal_id,
                         "expected_version": expected_version, "current_version": current.version},
            )

    @staticmethod
    def _owned_proposal(
        connection: sqlite3.Connection, proposal_id: str, session_id: str
    ) -> TemporaryRuleSetProposal:
        row = connection.execute(
            "SELECT * FROM ruleset_proposals WHERE proposal_id = ? AND session_id = ?",
            (proposal_id, session_id),
        ).fetchone()
        if row is None:
            raise ProposalNotFoundError("Proposal was not found in the current Session")
        payload = dict(row)
        payload["content"] = json.loads(payload.pop("content_json"))
        return TemporaryRuleSetProposal.model_validate(payload)

    @staticmethod
    def protect_temporary_judgement(configuration: DraftConfiguration,
                                    previous: DraftConfiguration | None = None) -> None:
        judgement = getattr(configuration, "judgement", None)
        if isinstance(judgement, TemporaryRuleSetJudgement):
            if judgement != getattr(previous, "judgement", None):
                reject("PROPOSAL_ADOPTION_TOOL_REQUIRED")

    def use_ruleset_proposal(self, command: UseRuleSetProposalInput, *, session_id: str,
                            turn_id: str, tool_call_id: str, runtime_turn_id: str, principal: str, conversation_db: Path,
                            normalize: Callable, before_write: Callable | None = None,
                            create_operation: tuple[str, str] | None = None,
                            draft_patch: dict | None = None, mutation_receipt: str | None = None) -> InvestigationDraft:
        command = UseRuleSetProposalInput.model_validate(command.model_dump(mode="json"))
        with draft_operations.validation_phase(create_operation is not None), self._connect() as connection:
            # Lock both existing SQLite stores before reading the approval basis.
            connection.execute("ATTACH DATABASE ? AS conversation", (str(conversation_db),))
            connection.execute("BEGIN IMMEDIATE")
            if before_write:
                before_write(connection)
            approval = resolve_approval(connection, session_id=session_id, turn_id=turn_id,
                                        principal=principal, presentation_id=command.presentation_id)
            presented = approval["presentation"]
            try:
                proposal = self._owned_proposal(connection, presented["proposal_id"], session_id)
            except ProposalNotFoundError:
                reject("PROPOSAL_NOT_PRESENTED")
            except (ValueError, TypeError, KeyError):
                reject("INVALID_PROPOSAL_PRESENTATION")
            if (proposal.version != presented["proposal_version"]
                    or proposal.content_hash != presented["content_hash"]
                    or ruleset_content_hash(proposal.content) != proposal.content_hash
                    or proposal.content.model_dump(mode="json") != presented["snapshot"]["content"]):
                reject("PROPOSAL_PRESENTATION_STALE",
                       "Proposal changed. Present the latest complete Proposal and wait for new explicit approval.")
            judgement = TemporaryRuleSetJudgement(
                strategy="temporary_ruleset", proposal_id=proposal.proposal_id,
                proposal_version=proposal.version, content_hash=proposal.content_hash,
                content=proposal.content,
            )
            now = self._now_text()
            if command.draft_id:
                try:
                    row = self._owned_draft_row(connection, command.draft_id, principal)
                except (DraftNotFoundError, PrincipalAccessDeniedError):
                    reject("DRAFT_NOT_AUTHORIZED")
                draft = self._draft(row)
                if draft.status != DraftStatus.DRAFT:
                    reject("DRAFT_NOT_EDITABLE")
                if draft.current_revision != command.expected_revision:
                    reject("DRAFT_REVISION_STALE")
                if draft_patch is None and getattr(draft.configuration, "judgement", None) == judgement:
                    return draft
                if not isinstance(draft.configuration, InvestigationDraftConfiguration):
                    reject("CONFIGURATION_INVALID", "Proposal approval requires a v4 Draft configuration.")
                configuration = draft.configuration.model_copy(update={"judgement": judgement})
                draft_id, revision = draft.id, draft.current_revision + 1
                title, objective = draft.title, draft.objective
                if draft_patch is not None:
                    configuration = InvestigationDraftConfiguration.model_validate({
                        **draft_patch['configuration'], 'judgement': judgement.model_dump(mode='json')})
                    title, objective = draft_patch['title'], draft_patch['objective']
            else:
                previous_approval = connection.execute(
                    "SELECT draft_id FROM ruleset_proposal_approvals WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
                existing_id = approval["current_draft_id"] or (previous_approval["draft_id"] if previous_approval else "")
                if existing_id:
                    existing = self._owned_draft_row(connection, existing_id, principal)
                    # Historical approvals identify frozen rounds too. Only an
                    # editable draft must be targeted; a confirmed round remains
                    # immutable while this adoption prepares the next round.
                    if existing["status"] == DraftStatus.DRAFT.value:
                        reject("DRAFT_TARGET_REQUIRED", "Use the existing Draft with its expected revision.",
                               draft_id=existing_id, expected_revision=existing["current_revision"])
                creation = command.create_draft
                configuration = InvestigationDraftConfiguration(
                    **creation.configuration.model_dump(mode="json"), judgement=judgement,
                )
                draft_id, revision = f"investigation-draft:{uuid4().hex}", 1
                title, objective = creation.title, creation.objective
            configuration = normalize(configuration, previous=draft.configuration if command.draft_id else None)
            self._validate_upload_source(connection, configuration, principal=principal,
                previous=draft.configuration if command.draft_id else None, draft_id=command.draft_id or '')
            from .scope_intent import bind_draft_state
            configuration = bind_draft_state(configuration, draft_id, principal)
            if (configuration.investigation.mode == "search"
                    and not (getattr(configuration.investigation.recall_plan, "terms", None)
                             or getattr(configuration.investigation.recall_plan, "enabled_main_terms", None))):
                reject("CONFIGURATION_INVALID", "Complete Recall configuration before adopting the Proposal.")
            payload = self._json(configuration.model_dump(mode="json"))
            if mutation_receipt:
                self._bind_draft_write(connection, mutation_receipt, principal, draft_id, revision)
            if command.draft_id:
                connection.execute(
                    """UPDATE investigation_drafts SET title=?, objective=?, configuration_json=?, current_revision=?,
                       updated_by=?, updated_at=? WHERE id=?""",
                    (title, objective, payload, revision, principal, now, draft_id),
                )
            else:
                connection.execute(
                    """INSERT INTO investigation_drafts
                       (id, owner_principal, status, current_revision, title, objective,
                        configuration_json, created_by, updated_by, created_at, updated_at)
                       VALUES (?, ?, 'DRAFT', 1, ?, ?, ?, ?, ?, ?, ?)""",
                    (draft_id, principal, title, objective, payload, principal, principal, now, now),
                )
            connection.execute(
                """INSERT INTO investigation_draft_revisions
                   (draft_id, revision, title, objective, configuration_json, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (draft_id, revision, title, objective, payload, principal, now),
            )
            connection.execute(
                """INSERT INTO ruleset_proposal_approvals
                   (approval_id, session_id, approving_user_turn_id, approving_user_message_id,
                    presentation_assistant_message_id, proposal_id, proposal_version, content_hash,
                    draft_id, draft_revision, approved_at, presentation_id, tool_call_id, runtime_turn_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (f"proposal-approval:{uuid4().hex}", session_id, approval["approving_user_turn_id"],
                 approval["approving_user_message_id"], presented["assistant_message_id"],
                 proposal.proposal_id, proposal.version, proposal.content_hash, draft_id, revision, now,
                 presented["presentation_id"], tool_call_id, runtime_turn_id),
            )
            if create_operation is not None:
                draft_operations.bind_draft(connection, create_operation, principal, draft_id)
            result = self._draft(self._owned_draft_row(connection, draft_id, principal))
        return result

    def _validate_upload_source(self, connection, configuration, *, principal, previous=None, draft_id=''):
        from .upload_source import manifest, validate_records, validate_transition
        value = validate_transition(configuration, previous)
        if value is not None:
            if previous is not None and manifest(previous) is None:
                # First binding must belong to the draft's chat, including REST
                # updates that have no conversation session in their arguments.
                from .rounds import require_member
                require_member(connection, value.session_id, principal, draft_id)
            validate_records(connection, value, principal=principal,
                             root=self.db_path.parent / 'attachments')

    def create_draft(
        self,
        *,
        principal: str,
        title: str,
        objective: str,
        configuration: DraftConfiguration,
        before_write: Callable | None = None,
        create_operation: tuple[str, str] | None = None,
        copy_source: tuple[str, str] | None = None,
    ) -> InvestigationDraft:
        if copy_source is None:
            self.protect_temporary_judgement(configuration)
        draft_id = f"investigation-draft:{uuid4().hex}"
        now = self._now_text()
        with draft_operations.validation_phase(create_operation is not None), self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if copy_source is not None:
                from .rounds import require_member
                source_session, source_id = copy_source
                require_member(connection, source_session, principal, source_id)
                source = self._draft(self._owned_draft_row(connection, source_id, principal))
                if source.status is DraftStatus.DRAFT or source.configuration != configuration:
                    raise ConfigurationValidationError('只能复制本会话已启动调查的原配置。', code='INVALID_ROUND_SOURCE')
                operation = connection.execute('SELECT session_id FROM draft_creation_operations WHERE id=? AND principal=?',
                    (create_operation[0] if create_operation else '', principal)).fetchone()
                if operation is None or operation[0] != source_session:
                    raise PrincipalAccessDeniedError('复制操作不属于原调查会话。')
            if before_write:
                before_write(connection)
            from .scope_intent import bind_draft_state
            configuration = bind_draft_state(configuration, draft_id, principal,
                copied_from_draft_id=copy_source[1] if copy_source else '')
            self._validate_upload_source(connection, configuration, principal=principal)
            configuration_json = self._json(configuration.model_dump(mode="json"))
            connection.execute(
                """
                INSERT INTO investigation_drafts (
                    id, owner_principal, status, current_revision, title, objective,
                    configuration_json, created_by, updated_by, created_at, updated_at
                ) VALUES (?, ?, 'DRAFT', 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    principal,
                    title,
                    objective,
                    configuration_json,
                    principal,
                    principal,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO investigation_draft_revisions (
                    draft_id, revision, title, objective, configuration_json,
                    created_by, created_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?)
                """,
                (draft_id, title, objective, configuration_json, principal, now),
            )
            if create_operation is not None:
                draft_operations.bind_draft(connection, create_operation, principal, draft_id)
        return self.get_draft(draft_id, principal=principal)

    def get_created_draft(self, operation_id: str, *, principal: str) -> InvestigationDraft:
        """Recover the committed creation revision, even if later edits exist."""
        with self._connect() as connection:
            operation = connection.execute(
                "SELECT * FROM draft_creation_operations WHERE id=? AND principal=? AND state='CREATED'",
                (operation_id, principal),
            ).fetchone()
            if operation is None:
                draft_operations.unknown()
            row = dict(self._owned_draft_row(connection, operation['draft_id'], principal))
            revision = connection.execute(
                'SELECT * FROM investigation_draft_revisions WHERE draft_id=? AND revision=1',
                (operation['draft_id'],),
            ).fetchone()
            if revision is None:
                draft_operations.unknown()
            for field in ('title', 'objective', 'configuration_json', 'created_by'):
                row[field] = revision[field]
            row.update(current_revision=1, updated_by=revision['created_by'], updated_at=revision['created_at'])
            return self._draft(row)

    def update_draft(
        self,
        draft_id: str,
        *,
        principal: str,
        expected_revision: int,
        title: str | None = None,
        objective: str | None = None,
        configuration: DraftConfiguration | None = None,
        before_write: Callable | None = None,
        mutation_receipt: str | None = None,
        _connection: sqlite3.Connection | None = None,
    ) -> InvestigationDraft:
        now = self._now_text()
        with (self._connect() if _connection is None else nullcontext(_connection)) as connection:
            if _connection is None:
                connection.execute("BEGIN IMMEDIATE")
            if before_write:
                before_write(connection)
            row = self._owned_draft_row(connection, draft_id, principal)
            if configuration is not None:
                self.protect_temporary_judgement(configuration, self._draft(row).configuration)
            if str(row["status"]) != DraftStatus.DRAFT.value:
                raise DraftAlreadyConfirmedError(draft_id)
            current_revision = int(row["current_revision"])
            if current_revision != expected_revision:
                raise DraftRevisionConflictError(
                    f"expected revision {expected_revision}, current revision is {current_revision}"
                )
            self._validate_upload_source(connection, configuration or self._draft(row).configuration,
                principal=principal, previous=self._draft(row).configuration, draft_id=draft_id)
            next_revision = current_revision + 1
            next_title = title if title is not None else str(row["title"])
            next_objective = objective if objective is not None else str(row["objective"])
            next_configuration = (
                configuration.model_dump(mode="json")
                if configuration is not None
                else parse_draft_configuration(
                    self._load_json(str(row["configuration_json"]))
                ).model_dump(mode="json")
            )
            configuration_json = self._json(next_configuration)
            updated = connection.execute(
                """
                UPDATE investigation_drafts
                SET current_revision = ?, title = ?, objective = ?,
                    configuration_json = ?, updated_by = ?, updated_at = ?
                WHERE id = ? AND owner_principal = ?
                  AND status = 'DRAFT' AND current_revision = ?
                """,
                (
                    next_revision,
                    next_title,
                    next_objective,
                    configuration_json,
                    principal,
                    now,
                    draft_id,
                    principal,
                    expected_revision,
                ),
            ).rowcount
            if updated != 1:
                raise DraftRevisionConflictError(draft_id)
            connection.execute(
                """
                INSERT INTO investigation_draft_revisions (
                    draft_id, revision, title, objective, configuration_json,
                    created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    next_revision,
                    next_title,
                    next_objective,
                    configuration_json,
                    principal,
                    now,
                ),
            )
            if mutation_receipt:
                self._bind_draft_write(connection, mutation_receipt, principal, draft_id, next_revision)
            if _connection is not None:
                return self._draft(self._owned_draft_row(connection, draft_id, principal))
        return self.get_draft(draft_id, principal=principal)

    @staticmethod
    def _bind_draft_write(connection, receipt_id, principal, draft_id, revision):
        changed = connection.execute("""UPDATE investigation_creation_tool_receipts
            SET committed_draft_id=?, committed_draft_revision=?
            WHERE receipt_id=? AND principal=? AND tool_name='configure_investigation_draft'
              AND status='STARTED' AND committed_draft_id=''""",
            (draft_id, revision, receipt_id, principal)).rowcount
        if changed != 1:
            raise IdempotencyConflictError('Draft write no longer owns the execution receipt')

    def recover_draft_write(self, receipt_id, principal, response):
        # Preserve the original failed attempt. Record separately the verified
        # response reconstructed from the atomically bound draft revision.
        draft = response['data']['draft']
        with self._connect() as conn:
            changed = conn.execute("""UPDATE investigation_creation_tool_receipts
                SET recovered_response_json=? WHERE receipt_id=? AND principal=?
                AND tool_name='configure_investigation_draft'
                AND committed_draft_id=? AND committed_draft_revision=?""",
                (self._json(response), receipt_id, principal, draft['id'], draft['current_revision'])).rowcount
            if changed != 1:
                raise IdempotencyConflictError('No committed draft revision for this recovery')

    def committed_draft_write(self, receipt_id, principal):
        with self._connect() as conn:
            row = conn.execute('''SELECT committed_draft_id,committed_draft_revision FROM investigation_creation_tool_receipts WHERE receipt_id=? AND principal=? AND tool_name='configure_investigation_draft' ''', (receipt_id, principal)).fetchone()
        return tuple(row) if row and row['committed_draft_id'] else None

    def get_draft(self, draft_id: str, *, principal: str) -> InvestigationDraft:
        with self._connect() as connection:
            row = self._owned_draft_row(connection, draft_id, principal)
        return self._draft(row)

    def confirm_and_queue(
        self,
        draft_id: str,
        *,
        principal: str,
        expected_revision: int,
        confirmed: bool,
        idempotency_key: str,
        request_fingerprint: str,
        resolved_configuration: dict[str, Any],
        confirmation_resolution: dict[str, Any] | None = None,
        search_terms_resolver: Callable[[InvestigationDraftConfiguration], list[str]] | None = None,
    ) -> InvestigationRun:
        if not confirmed:
            raise ConfirmationRequiredError("explicit confirmation is required")
        now = self._now_text()
        run_id = f"investigation-run:{uuid4().hex}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._idempotent_replay(
                connection,
                idempotency_key=idempotency_key,
                principal=principal,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                return self._run(replay)

            draft = self._owned_draft_row(connection, draft_id, principal)
            current_revision = int(draft["current_revision"])
            if current_revision != expected_revision:
                raise DraftRevisionConflictError(
                    f"expected revision {expected_revision}, current revision is {current_revision}"
                )
            from .scope_intent import ensure_execution_ready
            ensure_execution_ready(self._draft(draft).configuration, capability=getattr(self, 'geographic_capability', None))
            raw_plan = resolved_configuration.get('geographic_plan')
            if getattr(self._draft(draft).configuration, 'relevance_scope', None) is not None:
                capability = getattr(self, 'geographic_capability', None)
                if capability is None or not capability.allows_path(self.db_path):
                    raise ValueError('geographic store capability unavailable')
                capability.verify_confirmation(self._draft(draft), raw_plan)
            elif raw_plan is not None:
                raise ValueError('geographic plan on unscoped draft')
            existing = connection.execute(
                """
                SELECT * FROM investigation_runs
                WHERE owner_principal = ? AND draft_id = ? AND draft_revision = ?
                """,
                (principal, draft_id, expected_revision),
            ).fetchone()
            if existing is not None:
                self._record_idempotency_key(
                    connection,
                    idempotency_key=idempotency_key,
                    principal=principal,
                    request_fingerprint=request_fingerprint,
                    run_id=str(existing["id"]),
                    draft_id=draft_id,
                    draft_revision=expected_revision,
                    created_at=now,
                )
                return self._run(existing)

            if confirmation_resolution is None:
                draft_configuration = InvestigationConfiguration.model_validate_json(
                    str(draft["configuration_json"])
                )
                # Keep the legacy v2 snapshot free of M3-only account fields.
                legacy_execution = dict(resolved_configuration)
                for key in (
                    "crawler_account_id",
                    "crawler_account_display_name",
                    "crawler_account_confirmed_state",
                ):
                    legacy_execution.pop(key, None)
                snapshot = {
                    "schema_version": "investigation-run-config-v2",
                    "draft_id": draft_id,
                    "draft_revision": expected_revision,
                    "title": str(draft["title"]),
                    "objective": str(draft["objective"]),
                    "draft_configuration": draft_configuration.model_dump(mode="json"),
                    "execution": legacy_execution,
                }
            else:
                if "audit_policy" in confirmation_resolution:
                    resolution_v3 = ConfirmationResolutionV3.model_validate(
                        confirmation_resolution
                    )
                    snapshot = ConfirmedConfigurationSnapshotV3.model_validate(
                        {
                            "schema_version": "investigation-run-config-v3",
                            "draft_id": draft_id,
                            "draft_revision": expected_revision,
                            "title": str(draft["title"]),
                            "objective": str(draft["objective"]),
                            **resolution_v3.model_dump(mode="json"),
                            "max_notes": 1,
                            "confirmed_by": principal,
                            "confirmed_at": now,
                        }
                    ).model_dump(mode="json")
                else:
                    resolution = ConfirmationResolution.model_validate(
                        confirmation_resolution
                    )
                    snapshot = (ConfirmedConfigurationSnapshotV5 if raw_plan else ConfirmedConfigurationSnapshotV4).model_validate(
                        {
                            "schema_version": "investigation-run-config-v5" if raw_plan else "investigation-run-config-v4",
                            "draft_id": draft_id,
                            "draft_revision": expected_revision,
                            "title": str(draft["title"]),
                            "objective": str(draft["objective"]),
                            **resolution.model_dump(mode="json"),
                            "max_notes": resolution.execution.max_notes,
                            "requested_parameters": resolution.requested_parameters or self._draft(draft).configuration.task_parameters,
                            "confirmed_by": principal,
                            "confirmed_at": now,
                        }
                    ).model_dump(mode="json")
            # Prove the resolution was derived from the transaction's exact Draft revision.
            persisted = self._draft(draft)
            if isinstance(persisted.configuration, InvestigationDraftConfiguration):
                from .frozen import same_payload, validate_temporary_execution
                revision_row = connection.execute(
                    "SELECT configuration_json FROM investigation_draft_revisions WHERE draft_id=? AND revision=?",
                    (draft_id, expected_revision),
                ).fetchone()
                if revision_row is None or not same_payload(
                    json.loads(revision_row["configuration_json"]), persisted.configuration.model_dump(mode="json")
                ):
                    reject("CONFIGURATION_INVALID", "Persisted Draft revision content mismatch.")
                from .upload_source import manifest
                upload = manifest(persisted.configuration)
                if (upload is not None or snapshot.get('mode') == 'upload'
                        or snapshot['execution'].get('upload_manifest') is not None
                        or resolved_configuration.get('upload_manifest') is not None):
                    if (upload is None or snapshot.get('mode') != 'upload'
                            or snapshot['execution'].get('crawl_mode') != 'upload'
                            or snapshot['execution'].get('platform') != 'local'
                            or not same_payload(snapshot['execution'].get('upload_manifest'), upload.model_dump(mode='json'))
                            or not same_payload(snapshot['execution'], resolved_configuration)):
                        reject('CONFIGURATION_INVALID', 'Frozen upload source differs from expected Draft revision.')
                    self._validate_upload_source(connection, persisted.configuration, principal=principal)
                judgement = persisted.configuration.judgement
                if (persisted.configuration.investigation.mode == "detail"
                        or snapshot.get("mode") == "detail"
                        or snapshot["execution"].get("crawl_mode") == "detail"
                        or resolved_configuration.get("crawl_mode") == "detail"):
                    # Bind both confirmation inputs to this exact persisted target,
                    # for formal and temporary rules alike, inside the transaction.
                    if persisted.configuration.investigation.mode != "detail":
                        reject("CONFIGURATION_INVALID", "Frozen mode differs from expected Draft revision.")
                    target = persisted.configuration.investigation.post_url
                    execution = snapshot["execution"]
                    if (snapshot.get("mode") != "detail"
                            or execution.get("crawl_mode") != "detail"
                            or execution.get("platform") != persisted.configuration.platform.value
                            or execution.get("post_url") != target
                            or not same_payload(execution, resolved_configuration)):
                        reject("CONFIGURATION_INVALID", "Frozen target differs from expected Draft revision.")
                if isinstance(judgement, TemporaryRuleSetJudgement):
                    configuration = persisted.configuration
                    mode = configuration.investigation.mode
                    terms = []
                    creator_url = ""
                    if mode == "search":
                        plan = configuration.investigation.recall_plan
                        terms, _ = cap_search_terms(
                            plan.enabled_main_terms if plan.strategy == "existing_lexicon" else plan.terms
                        )
                        if search_terms_resolver is not None:
                            # Recompute from this transaction's persisted Draft,
                            # with formal resource reads under the caller's fence.
                            # Do not trust the proposed snapshot's order or merely
                            # compare sets: arbitrary permutations must still fail.
                            ordered = search_terms_resolver(configuration)
                            if sorted(ordered) != sorted(terms):
                                reject("CONFIGURATION_INVALID", "Search projection changed selected Draft terms.")
                            terms = ordered
                        elif plan.strategy == "temporary_terms" and plan.lexicon_content is not None:
                            terms = plan.lexicon_content.prioritize_search_terms(terms)
                    elif mode == "creator":
                        creator_url = configuration.investigation.creator_url
                    expected_fields = {"mode": mode, "platform": configuration.platform.value,
                                       "resolved_search_terms": terms, "creator_url": creator_url}
                    if any(not same_payload(snapshot.get(k), v) for k, v in expected_fields.items()):
                        reject("CONFIGURATION_INVALID", "Frozen configuration differs from expected Draft revision.")
                    execution = snapshot["execution"]
                    if (execution["platform"] != configuration.platform.value or execution["crawl_mode"] != mode
                            or execution["keyword"] != ",".join(terms) or execution["creator_url"] != creator_url):
                        reject("CONFIGURATION_INVALID", "Execution parameters differ from expected Draft revision.")
                    if not same_payload(snapshot.get("temporary_ruleset"), judgement.model_dump(mode="json")):
                        reject("CONFIGURATION_INVALID", "Frozen source differs from expected Draft revision.")
                    try:
                        validate_temporary_execution(judgement, snapshot["execution"])
                    except (ValueError, KeyError, TypeError) as exc:
                        reject("CONFIGURATION_INVALID", str(exc))
                elif snapshot.get("temporary_ruleset") is not None:
                    reject("CONFIGURATION_INVALID", "Temporary source does not match formal Draft.")
            if self.admission.enabled:
                admission_payload = dict(snapshot["execution"])
                # Server-owned opt-in metadata; never rewrite the frozen Run config.
                admission_payload.pop("collection_recovery_protocol", None)
                if (admission_payload.get("platform") == "dy"
                        and admission_payload.get("crawl_mode") == "search"):
                    if admission_payload.get("geographic_plan"):
                        admission_payload["collection_recovery_protocol"] = 2
                    elif settings.triage_mode in {"select", "compare"}:
                        admission_payload["collection_recovery_protocol"] = 1
                if (admission_payload.get("crawl_mode") in {"detail", "creator"}
                        and collection_recovery_protocol({**admission_payload,
                            "collection_recovery_protocol": 1}) == 1):
                    admission_payload["collection_recovery_protocol"] = 1
                self.admission.reserve(
                    connection, owner=principal, task_id=run_id, kind="investigation",
                    key="confirm:" + idempotency_key, payload=admission_payload,
                    request_hash=request_fingerprint,
                )
            connection.execute(
                """
                INSERT INTO investigation_runs (
                    id, owner_principal, draft_id, draft_revision, idempotency_key,
                    status, confirmed_configuration_json, confirmed_by, confirmed_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    principal,
                    draft_id,
                    expected_revision,
                    idempotency_key,
                    self._json(snapshot),
                    principal,
                    now,
                    now,
                    now,
                ),
            )
            self._record_idempotency_key(
                connection,
                idempotency_key=idempotency_key,
                principal=principal,
                request_fingerprint=request_fingerprint,
                run_id=run_id,
                draft_id=draft_id,
                draft_revision=expected_revision,
                created_at=now,
            )
            updated = connection.execute(
                """
                UPDATE investigation_drafts
                SET status = 'QUEUED', confirmed_revision = ?, confirmed_by = ?,
                    confirmed_at = ?, updated_by = ?, updated_at = ?
                WHERE id = ? AND owner_principal = ? AND current_revision = ?
                """,
                (
                    expected_revision,
                    principal,
                    now,
                    principal,
                    now,
                    draft_id,
                    principal,
                    expected_revision,
                ),
            ).rowcount
            if updated != 1:
                raise DraftRevisionConflictError(draft_id)
        return self.get_run(run_id, principal=principal)

    def replay_confirmation_identity(
        self,
        draft_id: str,
        *,
        principal: str,
        expected_revision: int,
        confirmed: bool,
        idempotency_key: str,
    ) -> InvestigationRun | None:
        """Replay a completed confirmation before consulting mutable resources."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            key = connection.execute(
                """
                SELECT * FROM investigation_run_idempotency_keys
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if key is not None:
                if (
                    not confirmed
                    or str(key["principal"]) != principal
                    or str(key["draft_id"]) != draft_id
                    or int(key["draft_revision"]) != expected_revision
                ):
                    raise IdempotencyConflictError(
                        "idempotency key is already bound to a different request"
                    )
                run = connection.execute(
                    """
                    SELECT * FROM investigation_runs
                    WHERE id = ? AND owner_principal = ?
                    """,
                    (str(key["run_id"]), principal),
                ).fetchone()
                if run is None:
                    raise IdempotencyConflictError(
                        "idempotency key does not resolve to an owned Run"
                    )
                return self._run(run)

            self._owned_draft_row(connection, draft_id, principal)
            existing = connection.execute(
                """
                SELECT * FROM investigation_runs
                WHERE owner_principal = ? AND draft_id = ? AND draft_revision = ?
                """,
                (principal, draft_id, expected_revision),
            ).fetchone()
            if existing is None or not confirmed:
                return None
            snapshot = self._load_json(
                str(existing["confirmed_configuration_json"])
            )
            config_hash = self._snapshot_config_hash(snapshot)
            fingerprint = self.confirmation_fingerprint(
                principal=principal,
                draft_id=draft_id,
                expected_revision=expected_revision,
                confirmed=True,
                confirmed_configuration_hash=config_hash,
            )
            self._record_idempotency_key(
                connection,
                idempotency_key=idempotency_key,
                principal=principal,
                request_fingerprint=fingerprint,
                run_id=str(existing["id"]),
                draft_id=draft_id,
                draft_revision=expected_revision,
                created_at=self._now_text(),
            )
            return self._run(existing)

    def replay_confirmation(
        self,
        draft_id: str,
        *,
        principal: str,
        expected_revision: int,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> InvestigationRun | None:
        now = self._now_text()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._idempotent_replay(
                connection,
                idempotency_key=idempotency_key,
                principal=principal,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                return self._run(replay)
            self._owned_draft_row(connection, draft_id, principal)
            existing = connection.execute(
                """
                SELECT * FROM investigation_runs
                WHERE owner_principal = ? AND draft_id = ? AND draft_revision = ?
                """,
                (principal, draft_id, expected_revision),
            ).fetchone()
            if existing is None:
                return None
            self._record_idempotency_key(
                connection,
                idempotency_key=idempotency_key,
                principal=principal,
                request_fingerprint=request_fingerprint,
                run_id=str(existing["id"]),
                draft_id=draft_id,
                draft_revision=expected_revision,
                created_at=now,
            )
            return self._run(existing)

    @staticmethod
    def confirmation_fingerprint(
        *,
        principal: str,
        draft_id: str,
        expected_revision: int,
        confirmed: bool,
        confirmed_configuration_hash: str = "",
    ) -> str:
        payload = json.dumps(
            {
                "action": "confirm_and_queue",
                "principal": principal,
                "draft_id": draft_id,
                "draft_revision": expected_revision,
                "confirmed": confirmed,
                "confirmed_configuration_hash": confirmed_configuration_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @classmethod
    def _snapshot_config_hash(cls, snapshot: dict[str, Any]) -> str:
        stored = str(snapshot.get("config_hash") or "").strip()
        if stored:
            return stored
        return hashlib.sha256(cls._json(snapshot).encode("utf-8")).hexdigest()

    def _idempotent_replay(
        self,
        connection: sqlite3.Connection,
        *,
        idempotency_key: str,
        principal: str,
        request_fingerprint: str,
    ) -> sqlite3.Row | None:
        key_row = connection.execute(
            """
            SELECT request_fingerprint, run_id
            FROM investigation_run_idempotency_keys
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()
        if key_row is None:
            return None
        if str(key_row["request_fingerprint"]) != request_fingerprint:
            raise IdempotencyConflictError(
                "idempotency key is already bound to a different request"
            )
        return connection.execute(
            """
            SELECT * FROM investigation_runs
            WHERE id = ? AND owner_principal = ?
            """,
            (str(key_row["run_id"]), principal),
        ).fetchone()

    @staticmethod
    def _record_idempotency_key(
        connection: sqlite3.Connection,
        *,
        idempotency_key: str,
        principal: str,
        request_fingerprint: str,
        run_id: str,
        draft_id: str,
        draft_revision: int,
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO investigation_run_idempotency_keys (
                idempotency_key, principal, request_fingerprint, run_id,
                draft_id, draft_revision, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                idempotency_key,
                principal,
                request_fingerprint,
                run_id,
                draft_id,
                draft_revision,
                created_at,
            ),
        )

    def get_run(self, run_id: str, *, principal: str) -> InvestigationRun:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM investigation_runs
                WHERE id = ? AND owner_principal = ?
                """,
                (run_id, principal),
            ).fetchone()
            if row is None:
                exists = connection.execute(
                    "SELECT 1 FROM investigation_runs WHERE id = ?", (run_id,)
                ).fetchone()
                if exists is not None:
                    raise PrincipalAccessDeniedError(run_id)
                raise RunNotFoundError(run_id)
        return self._run(row)

    def find_run_for_draft(
        self, draft_id: str, *, principal: str
    ) -> InvestigationRun | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM investigation_runs
                WHERE draft_id = ? AND owner_principal = ?
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (draft_id, principal),
            ).fetchone()
        return self._run(row) if row is not None else None

    def owner_principals_for_report(
        self, *, report_version_id: str, task_id: str
    ) -> frozenset[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT owner_principal
                FROM investigation_runs
                WHERE (report_version_id <> '' AND report_version_id = ?)
                   OR (job_id <> '' AND job_id = ?)
                   OR id = ?
                """,
                (report_version_id, task_id, task_id),
            ).fetchall()
        return frozenset(str(row["owner_principal"]) for row in rows)

    def authorized_published_report_version_ids(
        self, *, run_id: str, current_report_version_id: str
    ) -> tuple[str, ...]:
        """Return published peer reports owned by the current M3 Run principal.

        The current Run and ReportVersion must match before its principal can be
        used as an authorization root. Report-template filtering remains the
        responsibility of the report runtime, which owns the published body.
        """

        normalized_run_id = str(run_id or "").strip()
        normalized_report_version_id = str(
            current_report_version_id or ""
        ).strip()
        if not normalized_run_id or not normalized_report_version_id:
            return ()
        with self._connect() as connection:
            owner = connection.execute(
                """
                SELECT owner_principal
                FROM investigation_runs
                WHERE id = ? AND status = 'PUBLISHED'
                  AND report_version_id = ? AND report_version_id <> ''
                """,
                (normalized_run_id, normalized_report_version_id),
            ).fetchone()
            if owner is None:
                return ()
            rows = connection.execute(
                """
                SELECT report_version_id, MIN(created_at) AS first_created_at
                FROM investigation_runs
                WHERE owner_principal = ? AND status = 'PUBLISHED'
                  AND report_version_id <> '' AND report_version_id <> ?
                GROUP BY report_version_id
                ORDER BY first_created_at, report_version_id
                """,
                (str(owner["owner_principal"]), normalized_report_version_id),
            ).fetchall()
        return tuple(str(row["report_version_id"]) for row in rows)

    def get_run_for_job(self, job_id: str) -> InvestigationRun | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM investigation_runs WHERE job_id=?", (job_id,)).fetchone()
        return self._run(row) if row is not None else None

    def manages_job(self, job_id: str) -> bool:
        """Include the ensure_job/bind_job window; worker owns expired Runs too."""
        from .adapters import AuditPipelineExecutionAdapter
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, job_id FROM investigation_runs WHERE job_id=? OR job_id=''",
                (job_id,),
            ).fetchall()
        return any(row["job_id"] == job_id or (
            not row["job_id"]
            and AuditPipelineExecutionAdapter.job_id_for_run(row["id"]) == job_id
        ) for row in rows)

    def local_resume_replay(self, job_id, *, action, request_key, analyze_limit=0):
        with self._connect() as db:
            row = db.execute("""SELECT c.*,r.job_id FROM investigation_resume_commands c
                JOIN investigation_runs r ON r.id=c.run_id WHERE c.request_key=?""", (request_key,)).fetchone()
        if row is None:
            return False
        if (row["job_id"], row["action"], row["analyze_limit"]) != (job_id, action, analyze_limit):
            raise ValueError("同一恢复请求不能改变内容")
        return True

    def enqueue_local_resume(self, job_id, *, action, request_key, analyze_limit=0, owner=None):
        """Persist an explicit recovery authorization before exposing it to a worker."""
        from backend.audit_agent.job_state import RECOVERABLE_CRAWL_FAILURE_CODES
        if action not in {"resume_crawl", "resume_analysis", "backfill_analysis", "finish_collection"}:
            raise ValueError("Unsupported recovery action")
        with (self.admission.connect() if self.admission.enabled else self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM investigation_runs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise ValueError("Investigation Run missing")
            admission = db.execute("SELECT * FROM task_admissions WHERE task_id=?", (row['id'],)).fetchone() if self.admission.enabled else None
            payload = json.loads(admission['payload_json']) if admission else {}
            frozen = json.loads(row["confirmed_configuration_json"])["execution"]
            marked = (admission is not None and admission['kind'] == 'investigation'
                and collection_recovery_protocol(payload) is not None)
            if (frozen.get('crawl_mode') == 'detail' or payload.get('crawl_mode') == 'detail') and (
                    not marked or payload.get('crawl_mode') != 'detail'):
                raise ValueError('单帖恢复合同无效，不能使用旧任务恢复入口')
            upload = frozen.get('crawl_mode') == 'upload' or payload.get('crawl_mode') == 'upload'
            if upload:
                if (frozen.get('platform') != 'local' or frozen.get('crawl_mode') != 'upload'
                        or not frozen.get('upload_manifest')
                        or action not in {'resume_analysis', 'backfill_analysis'}):
                    raise ValueError('上传恢复合同无效')
                if self.admission.enabled and (admission is None or admission['kind'] != 'investigation'
                        or any(payload.get(key) != value for key, value in frozen.items())):
                    raise ValueError('上传恢复准入配置与冻结配置不一致')
                if owner != row['owner_principal']:
                    raise ValueError('只能恢复自己的上传任务')
            admitted_recovery = marked or (upload and self.admission.enabled)
            if admitted_recovery:
                if (owner != row['owner_principal'] or owner != admission['owner_id']
                        or admission['job_id'] != job_id or admission['state'] != 'RESERVED'
                        or admission['decision'] != 'OPEN'):
                    raise ValueError('任务授权或准入状态不允许恢复')
                self.admission.validate_user(db, owner)
            elif action == 'finish_collection':
                raise ValueError('结束采集需通过已标记的统一恢复入口')
            old = db.execute("SELECT * FROM investigation_resume_commands WHERE request_key=?", (request_key,)).fetchone()
            if old:
                if (old["run_id"], old["action"], old["analyze_limit"]) != (row["id"], action, analyze_limit):
                    raise ValueError("同一恢复请求不能改变内容")
                return False
            if admitted_recovery and admission['queue_state'] != 'HELD':
                raise ValueError('请等待当前任务执行结束后再恢复')
            if analyze_limit and analyze_limit != int(frozen.get("analyze_limit") or 0):
                raise ValueError("恢复不能修改已确认的分析数量")
            allowed = set(RECOVERABLE_CRAWL_FAILURE_CODES) | {"audit_job_stopped", "analysis_pending", "geographic_preflight_deferred", "resume_preparation_failed"}
            if marked:
                # Typed terminal outcomes only. An arbitrary error string is not
                # authorization to discard unknown operations or their budgets.
                allowed |= {'collection_recovery_' + reason for reason in (
                    'wait_budget_exhausted', 'execution_budget_exhausted', 'launch_budget_exhausted',
                    'request_budget_exhausted', 'recovery_summary_reconciliation_required',
                    'geographic_summary_reconciliation_required', 'recovery_summary_publication_unknown')}
                if (collection_recovery_protocol(payload) == 1
                        and payload.get('crawl_mode') == frozen.get('crawl_mode') == 'creator'):
                    allowed.add('collection_recovery_creator_delivery_reconciliation_required')
                if action == 'finish_collection' and row['status'] == 'INTERRUPTED':
                    allowed.add('collection_recovery_platform_verification_required')
            analysis_completion = (action in {"resume_analysis", "backfill_analysis"}
                and row["status"] == "AUDIT_COMPLETED" and not row["report_version_id"])
            if not analysis_completion and (row["status"] not in {"INTERRUPTED", "FAILED"} or row["error_code"] not in allowed):
                raise ValueError("调查当前状态或失败原因不支持自动恢复")
            if db.execute("SELECT 1 FROM investigation_resume_commands WHERE run_id=? AND state='started'", (row["id"],)).fetchone():
                raise ValueError("上次恢复结果尚未确定，不能重复执行")
            db.execute("UPDATE investigation_resume_commands SET state='superseded' WHERE run_id=? AND state='queued'", (row["id"],))
            db.execute("INSERT INTO investigation_resume_commands (request_key,run_id,action,analyze_limit,state,created_at) VALUES (?,?,?,?,?,?)",
                       (request_key, row["id"], action, analyze_limit, "queued", self._now_text()))
            if admitted_recovery:
                payload.pop('resume_action', None)
                db.execute("UPDATE task_admissions SET queue_state='QUEUED',execution_token='',payload_json=?,updated_at=? WHERE id=?",
                    (json.dumps(payload), self._now_text(), admission['id']))
            db.execute("""UPDATE investigation_runs SET status='RUNNING', recovery_required=1,
                claim_token='', claimed_by='', claimed_at='', heartbeat_at='', completed_at='', updated_at=?
                WHERE id=?""", (self._now_text(), row["id"]))
        return True

    def cancel_queued_local_resume(self, job_id, *, action="stop_all", signal=None, settle=None):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cancelled = db.execute("""UPDATE investigation_resume_commands SET state='cancelled',cancel_action=?
                WHERE state IN ('queued','cancelled') AND rowid IN (
                    SELECT MAX(c.rowid) FROM investigation_resume_commands c
                    JOIN investigation_runs r ON r.id=c.run_id WHERE r.job_id=?
                )""", (action, job_id)).rowcount
            # A queued command is cancelled entirely in this database. Its worker
            # materializes the stop projection from the durable action. Once a
            # command started, prepare has committed and will not clear flags again.
            if not cancelled:
                latest = db.execute("""SELECT c.state,c.cancel_action,r.status AS run_status
                    FROM investigation_resume_commands c JOIN investigation_runs r ON r.id=c.run_id
                    WHERE r.job_id=? ORDER BY c.rowid DESC LIMIT 1""", (job_id,)).fetchone()
                # A finished cancellation never launched a pipeline. A later
                # control must settle synchronously, since no runner will consume
                # a transitional 'stopping' state. Newer resumes replace this
                # proof and retain the normal active-run signal path.
                quiescent = (latest is not None and latest["state"] == "finished"
                    and latest["cancel_action"] in {"stop_all", "pause_crawl", "pause_analysis", "stop_analysis"}
                    and latest["run_status"] in {RunStatus.RUNNING.value, RunStatus.INTERRUPTED.value})
                if quiescent and settle is not None:
                    settle()
                elif signal is not None:
                    signal()

    def take_local_resume(self, run_id, claim_token, *, start=False, prepare=None,
                          include_started=False, request_key=None):
        from .execution_health import owned_run_writer
        with owned_run_writer(self, run_id, claim_token, RunStatus.RUNNING) as db:
            row = db.execute("SELECT * FROM investigation_resume_commands WHERE run_id=? ORDER BY rowid DESC LIMIT 1", (run_id,)).fetchone()
            states = {"queued", "cancelled", "started"} if include_started else {"queued", "cancelled"}
            if row is None or row["state"] not in states:
                return None
            if request_key is not None and row["request_key"] != request_key:
                raise LeaseLostError("Resume command identity changed")
            if row["state"] == "started":
                return dict(row)
            if row["state"] == "cancelled":
                return None if start else dict(row)
            if start:
                if self.admission.enabled:
                    admission = db.execute('SELECT * FROM task_admissions WHERE task_id=?', (run_id,)).fetchone()
                    payload = json.loads(admission['payload_json']) if admission else {}
                    # Even a malformed marked contract must retain its admission fence.
                    protocol = payload.get('collection_recovery_protocol')
                    run = db.execute('SELECT * FROM investigation_runs WHERE id=?', (run_id,)).fetchone()
                    frozen = json.loads(run['confirmed_configuration_json'])['execution']
                    upload = frozen.get('crawl_mode') == 'upload' or payload.get('crawl_mode') == 'upload'
                    if upload and (admission is None or admission['kind'] != 'investigation'
                            or admission['owner_id'] != run['owner_principal']
                            or admission['job_id'] != run['job_id']
                            or any(payload.get(key) != value for key, value in frozen.items())):
                        raise LeaseLostError('Upload recovery admission changed before prepare')
                    if (type(protocol) is int and protocol in {1, 2}) or upload:
                        if (admission['decision'] != 'OPEN' or admission['state'] != 'RESERVED'
                                or admission['execution_token'] != claim_token):
                            raise LeaseLostError('Recovery command admission changed before prepare')
                        self.admission.validate_user(db, admission['owner_id'])
                if prepare is not None:
                    prepare()
                db.execute("UPDATE investigation_resume_commands SET state='started' WHERE request_key=?", (row["request_key"],))
            return dict(row)

    def finish_cancelled_local_resume(self, run_id, claim_token, job_id, *, project):
        """Fence the short Job projection and command completion; no network I/O."""
        from .execution_health import owned_run_writer
        with owned_run_writer(self, run_id, claim_token, RunStatus.RUNNING) as db:
            row = db.execute("SELECT * FROM investigation_runs WHERE id=?", (run_id,)).fetchone()
            if (not claim_token or row is None or row["claim_token"] != claim_token
                    or row["status"] != RunStatus.RUNNING.value or row["job_id"] != job_id):
                raise LeaseLostError("Cancelled recovery no longer owns its Run and Job")
            command = db.execute(
                "SELECT * FROM investigation_resume_commands WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if command is None or command["state"] != "cancelled":
                raise LeaseLostError("Cancelled recovery command is no longer current")
            project(command["cancel_action"] or "stop_all")
            db.execute("UPDATE investigation_resume_commands SET state='finished' WHERE request_key=? AND run_id=?",
                       (command["request_key"], run_id))

    def finish_local_resume(self, run_id, claim_token, request_key):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._owned_run(db, run_id, claim_token, RunStatus.RUNNING)
            db.execute("UPDATE investigation_resume_commands SET state='finished' WHERE request_key=? AND run_id=?", (request_key, run_id))

    def requeue_interrupted_run_for_job(self, job_id: str) -> bool:
        """Re-open a paused/stopped Run after its durable Job finishes resuming.

        The Job remains the source of truth for crawl and analysis checkpoints.
        This transition only re-enables the Investigation worker so it can
        classify the completed Job and continue report generation.
        """
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = 'RUNNING', recovery_required = 1,
                    claimed_by = '', claim_token = '', claimed_at = '', heartbeat_at = '',
                    error_code = '', error_message = '', completed_at = '', updated_at = ?
                WHERE job_id = ? AND status = 'INTERRUPTED'
                """,
                (now, job_id),
            ).rowcount
        return updated == 1

    def begin_recoverable_crawl_for_job(
        self,
        job_id: str,
        *,
        failure_code: str,
        allowed_error_codes: frozenset[str],
    ) -> bool:
        """Move only an explicitly recoverable failed Run into recovery."""
        normalized_failure_code = str(failure_code or "").strip()
        if not allowed_error_codes or normalized_failure_code not in allowed_error_codes:
            return False
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = 'INTERRUPTED', recovery_required = 1,
                    claimed_by = '', claim_token = '', claimed_at = '', heartbeat_at = '',
                    error_code = '', error_message = '', completed_at = '', updated_at = ?
                WHERE job_id = ? AND status = 'FAILED'
                """,
                (now, job_id),
            ).rowcount
        return updated == 1

    def fail_recovery_for_job(
        self, job_id: str, *, error_code: str, error_message: str
    ) -> bool:
        """Return an in-progress recovery to FAILED with its latest cause."""
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = 'FAILED', recovery_required = 0,
                    claimed_by = '', claim_token = '', claimed_at = '', heartbeat_at = '',
                    error_code = ?, error_message = ?, completed_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'INTERRUPTED' AND recovery_required = 1
                """,
                (str(error_code)[:200], str(error_message)[:4_000], now, now, job_id),
            ).rowcount
        return updated == 1

    def get_run_for_worker(self, run_id: str) -> InvestigationRun:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM investigation_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise RunNotFoundError(run_id)
        return self._run(row)

    def claim_next(
        self,
        worker_id: str,
        *,
        lease_timeout_seconds: int = 300,
        task_id: str | None = None,
    ) -> InvestigationRun | None:
        now_value = self.clock()
        now = self._datetime_text(now_value)
        stale_before = self._datetime_text(
            now_value - timedelta(seconds=max(1, int(lease_timeout_seconds)))
        )
        claim_token = uuid4().hex
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            candidate = connection.execute(
                """
                SELECT * FROM investigation_runs
                WHERE (? IS NULL OR id = ?)
                  AND id NOT IN (SELECT run_id FROM investigation_run_execution_holds)
                  AND (? = 0 OR id IN (SELECT task_id FROM task_admissions WHERE state='RESERVED' AND decision!='CANCELLED'))
                  AND (status = 'QUEUED'
                   OR (
                       status IN ('RUNNING', 'REPORT_GENERATING')
                       AND (heartbeat_at = '' OR heartbeat_at <= ?)
                   ))
                ORDER BY
                    CASE status
                        WHEN 'REPORT_GENERATING' THEN 0
                        WHEN 'RUNNING' THEN 1
                        ELSE 2
                    END,
                    created_at,
                    id
                LIMIT 1
                """,
                (task_id, task_id, int(self.admission.enabled), stale_before),
            ).fetchone()
            if candidate is None:
                return None
            prior_status = str(candidate["status"])
            next_status = (
                RunStatus.RUNNING.value
                if prior_status == RunStatus.QUEUED.value
                else prior_status
            )
            recovery_required = 0 if prior_status == RunStatus.QUEUED.value else 1
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = ?, claimed_by = ?, claim_token = ?, claimed_at = ?,
                    heartbeat_at = ?, recovery_required = ?,
                    started_at = CASE WHEN started_at = '' THEN ? ELSE started_at END,
                    error_code = '', error_message = '', updated_at = ?
                WHERE id = ? AND status = ?
                  AND (
                      status = 'QUEUED'
                      OR heartbeat_at = ''
                      OR heartbeat_at <= ?
                  )
                """,
                (
                    next_status,
                    worker_id,
                    claim_token,
                    now,
                    now,
                    recovery_required,
                    now,
                    now,
                    str(candidate["id"]),
                    prior_status,
                    stale_before,
                ),
            ).rowcount
            if updated != 1:
                return None
            claimed = connection.execute(
                "SELECT * FROM investigation_runs WHERE id = ?",
                (str(candidate["id"]),),
            ).fetchone()
        return self._run(claimed)

    def defer_unstarted_account_selection(self, run_id: str, claim_token: str) -> bool:
        """Return only a proven never-started claim to the existing queue.

        An account grant can disappear after selection but before admission.start.
        Preserve the same reservation and charge; never requeue a possible launch,
        a Job, a recovery attempt or an unknown admission-start outcome.
        """
        with closing(self.admission.connect(timeout=.2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            run = db.execute('SELECT * FROM investigation_runs WHERE id=?', (run_id,)).fetchone()
            if run is None or not claim_token or run['claim_token'] != claim_token:
                raise LeaseLostError('Initial selection claim was replaced')
            admission = db.execute("SELECT * FROM task_admissions WHERE task_id=? AND state='RESERVED'",
                                   (run_id,)).fetchone()
            if (run['status'] != 'RUNNING' or run['job_id'] or run['pipeline_started_at']
                    or run['pipeline_returned_at'] or run['recovery_required']
                    or admission is None or admission['decision'] != 'OPEN'
                    or admission['queue_state'] != 'QUEUED' or admission['execution_token']
                    or admission['job_id'] or admission['collection_phase'] != 'NOT_STARTED'):
                return False
            self.admission.validate_user(db, admission['owner_id'])
            now = self._now_text()
            db.execute("UPDATE investigation_runs SET status='QUEUED',claim_token='',claimed_by='',"
                       "claimed_at='',heartbeat_at='',started_at='',updated_at=? WHERE id=?",
                       (now, run_id))
            db.execute("UPDATE task_admissions SET resource_account_id='',"
                       "waiting_reason='account_authorization_changed',updated_at=? WHERE id=?",
                       (now, admission['id']))
        return True

    def heartbeat(self, run_id: str, claim_token: str) -> bool:
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs SET heartbeat_at = ?, updated_at = ?
                WHERE id = ? AND claim_token = ?
                  AND status IN ('RUNNING', 'REPORT_GENERATING')
                """,
                (now, now, run_id, claim_token),
            ).rowcount
        return updated == 1

    def heartbeat_attempt(self, run_id, claim_token, stamp, *, timeout=.2):
        """Renew one exact attempt; (claim token, stamp) is its durable receipt.

        A retry retains the same stamp. It cannot extend a lease merely by
        waiting, and an old attempt cannot overwrite a later confirmation.
        Only a proven rollback licenses a BUSY replay. Other exceptions must
        be reconciled with heartbeat_receipt before any further write.
        """
        connection = sqlite3.connect(self.db_path, timeout=timeout)
        step = "begin"
        try:
            connection.execute("BEGIN IMMEDIATE")
            step = "body"
            updated = connection.execute(
                "UPDATE investigation_runs SET heartbeat_at=?,updated_at=? "
                "WHERE id=? AND claim_token=? AND status IN ('RUNNING','REPORT_GENERATING') "
                "AND (heartbeat_at='' OR heartbeat_at<=?)",
                (stamp, stamp, run_id, claim_token, stamp),
            ).rowcount
            step = "commit"
            connection.commit()
            return updated == 1
        except Exception as exc:
            rolled_back = False
            try:
                # COMMIT may have succeeded before its acknowledgement failed.
                # No active transaction is not proof of rollback.
                if connection.in_transaction:
                    connection.rollback()
                    rolled_back = not connection.in_transaction
                elif step == "begin":
                    rolled_back = True
            finally:
                if isinstance(exc, sqlite3.Error):
                    exc.heartbeat_rolled_back = rolled_back
            raise
        finally:
            connection.close()

    def heartbeat_receipt(self, run_id, claim_token, *, timeout=.2):
        """Read current ownership and the exact committed renewal stamp."""
        connection = sqlite3.connect(self.db_path, timeout=timeout)
        try:
            row = connection.execute(
                "SELECT heartbeat_at FROM investigation_runs WHERE id=? AND claim_token=? "
                "AND status IN ('RUNNING','REPORT_GENERATING')", (run_id, claim_token),
            ).fetchone()
        except sqlite3.Error as exc:
            # Certify a read-only retry only after successful connection close.
            # A close failure replaces this error and carries no such proof.
            connection.close()
            exc.execution_claim_read_closed = True
            raise
        except BaseException:
            connection.close()
            raise
        else:
            connection.close()
        return None if row is None else str(row[0])

    def owns_claim(self, run_id: str, claim_token: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM investigation_runs
                WHERE id = ? AND claim_token = ?
                  AND status IN ('RUNNING', 'REPORT_GENERATING')
                """,
                (run_id, claim_token),
            ).fetchone()
        return row is not None

    def bind_job(self, run_id: str, claim_token: str, job_id: str) -> InvestigationRun:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._owned_run(connection, run_id, claim_token, RunStatus.RUNNING)
            current = str(row["job_id"])
            if current and current != job_id:
                raise InvalidStateTransitionError("run is already bound to another Job")
            now = self._now_text()
            connection.execute(
                """
                UPDATE investigation_runs SET job_id = ?, updated_at = ?
                WHERE id = ? AND claim_token = ? AND status = 'RUNNING'
                """,
                (job_id, now, run_id, claim_token),
            )
            if self.admission.enabled:
                connection.execute("UPDATE task_admissions SET job_id=? WHERE task_id=? AND state='RESERVED'",(job_id,run_id))
        return self.get_run_for_worker(run_id)

    def mark_pipeline_started(
        self, run_id: str, claim_token: str
    ) -> InvestigationRun:
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET pipeline_started_at = ?, updated_at = ?
                WHERE id = ? AND claim_token = ? AND status = 'RUNNING'
                  AND job_id <> '' AND pipeline_started_at = ''
                """,
                (now, now, run_id, claim_token),
            ).rowcount
        if updated != 1:
            raise InvalidStateTransitionError("Pipeline start marker rejected")
        return self.get_run_for_worker(run_id)

    def mark_pipeline_returned(
        self, run_id: str, claim_token: str
    ) -> InvestigationRun:
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET pipeline_returned_at = ?, updated_at = ?
                WHERE id = ? AND claim_token = ? AND status = 'RUNNING'
                  AND pipeline_started_at <> ''
                """,
                (now, now, run_id, claim_token),
            ).rowcount
        if updated != 1:
            raise InvalidStateTransitionError("Pipeline return marker rejected")
        return self.get_run_for_worker(run_id)

    def mark_report_generating(
        self, run_id: str, claim_token: str
    ) -> InvestigationRun:
        now = self._now_text()
        generation_key = self.generation_key_for_run(run_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = 'REPORT_GENERATING', heartbeat_at = ?, updated_at = ?
                WHERE id = ? AND claim_token = ? AND status = 'RUNNING' AND job_id <> ''
                """,
                (now, now, run_id, claim_token),
            ).rowcount
            if updated != 1:
                raise InvalidStateTransitionError(
                    "RUNNING -> REPORT_GENERATING rejected"
                )
            connection.execute(
                """
                INSERT INTO investigation_report_generation_bindings (
                    run_id, generation_key, state, created_at, updated_at
                ) VALUES (?, ?, 'RESERVED', ?, ?)
                ON CONFLICT(run_id) DO NOTHING
                """,
                (run_id, generation_key, now, now),
            )
            binding = connection.execute(
                """
                SELECT * FROM investigation_report_generation_bindings
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if binding is None or str(binding["generation_key"]) != generation_key:
                raise InvalidStateTransitionError("report generation binding conflict")
        return self.get_run_for_worker(run_id)

    def mark_audit_completed(
        self, run_id: str, claim_token: str
    ) -> InvestigationRun:
        return self._mark_terminal(
            run_id,
            claim_token,
            RunStatus.AUDIT_COMPLETED,
            error_code="",
            error_message="",
        )

    @staticmethod
    def generation_key_for_run(run_id: str) -> str:
        digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        return f"m3-report-generation:{digest}"

    def get_report_binding(self, run_id: str) -> ReportGenerationBinding | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM investigation_report_generation_bindings
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        return ReportGenerationBinding.model_validate(dict(row)) if row else None

    def bind_report_generation_started(
        self,
        run_id: str,
        *,
        generation_key: str,
        r31_run_id: str,
        report_version_id: str,
    ) -> ReportGenerationBinding:
        """Bind the R3.1 identity even if the initiating lease just expired."""

        now = self._now_text()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM investigation_report_generation_bindings
                WHERE run_id = ? AND generation_key = ?
                """,
                (run_id, generation_key),
            ).fetchone()
            if row is None:
                raise InvalidStateTransitionError("report generation binding is missing")
            current_run_id = str(row["r31_run_id"])
            current_version_id = str(row["report_version_id"])
            if current_run_id and (
                current_run_id != r31_run_id
                or current_version_id != report_version_id
            ):
                raise InvalidStateTransitionError(
                    "InvestigationRun is already bound to another R3.1 generation"
                )
            if not current_run_id:
                connection.execute(
                    """
                    UPDATE investigation_report_generation_bindings
                    SET r31_run_id = ?, report_version_id = ?, state = 'STARTED',
                        updated_at = ?
                    WHERE run_id = ? AND generation_key = ? AND r31_run_id = ''
                    """,
                    (r31_run_id, report_version_id, now, run_id, generation_key),
                )
        binding = self.get_report_binding(run_id)
        if binding is None:
            raise InvalidStateTransitionError("report generation binding disappeared")
        return binding

    def mark_report_binding_published(
        self,
        run_id: str,
        claim_token: str,
        *,
        report_version_id: str,
    ) -> ReportGenerationBinding:
        now = self._now_text()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._owned_run(
                connection, run_id, claim_token, RunStatus.REPORT_GENERATING
            )
            updated = connection.execute(
                """
                UPDATE investigation_report_generation_bindings
                SET state = 'PUBLISHED', updated_at = ?
                WHERE run_id = ? AND report_version_id = ?
                  AND state IN ('STARTED', 'PUBLISHED')
                """,
                (now, run_id, report_version_id),
            ).rowcount
            if updated != 1:
                raise InvalidStateTransitionError(
                    "published ReportVersion does not match generation binding"
                )
        binding = self.get_report_binding(run_id)
        if binding is None:
            raise InvalidStateTransitionError("report generation binding disappeared")
        return binding

    def mark_published(
        self,
        run_id: str,
        claim_token: str,
        *,
        report_version_id: str,
        report_session_id: str,
    ) -> InvestigationRun:
        now = self._now_text()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            binding = connection.execute(
                """
                SELECT * FROM investigation_report_generation_bindings
                WHERE run_id = ? AND report_version_id = ? AND state = 'PUBLISHED'
                """,
                (run_id, report_version_id),
            ).fetchone()
            if binding is None:
                raise InvalidStateTransitionError(
                    "Run cannot publish without its fenced report binding"
                )
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = 'PUBLISHED', report_version_id = ?, report_session_id = ?,
                    claimed_by = '', claim_token = '', claimed_at = '', heartbeat_at = '',
                    recovery_required = 0, error_code = '', error_message = '',
                    completed_at = ?, updated_at = ?
                WHERE id = ? AND claim_token = ? AND status = 'REPORT_GENERATING'
                """,
                (
                    report_version_id,
                    report_session_id,
                    now,
                    now,
                    run_id,
                    claim_token,
                ),
            ).rowcount
        if updated != 1:
            raise InvalidStateTransitionError("REPORT_GENERATING -> PUBLISHED rejected")
        return self.get_run_for_worker(run_id)

    def defer_report_completion(
        self,
        run_id: str,
        claim_token: str,
        *,
        error_message: str,
    ) -> InvestigationRun:
        """Release a published report finalization for a fenced, safe retry."""

        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET claimed_by = '', claim_token = '', claimed_at = '', heartbeat_at = '',
                    recovery_required = 1,
                    error_code = 'report_completion_retryable', error_message = ?,
                    completed_at = '', updated_at = ?
                WHERE id = ? AND claim_token = ? AND status = 'REPORT_GENERATING'
                """,
                (error_message[:4_000], now, run_id, claim_token),
            ).rowcount
        if updated != 1:
            raise InvalidStateTransitionError("report completion retry release rejected")
        return self.get_run_for_worker(run_id)

    def mark_failed(
        self, run_id: str, claim_token: str, *, error_code: str, error_message: str
    ) -> InvestigationRun:
        return self._mark_terminal(
            run_id,
            claim_token,
            RunStatus.FAILED,
            error_code=error_code,
            error_message=error_message,
        )

    def mark_interrupted(
        self, run_id: str, claim_token: str, *, error_code: str, error_message: str
    ) -> InvestigationRun:
        return self._mark_terminal(
            run_id,
            claim_token,
            RunStatus.INTERRUPTED,
            error_code=error_code,
            error_message=error_message,
        )

    def _mark_terminal(
        self,
        run_id: str,
        claim_token: str,
        status: RunStatus,
        *,
        error_code: str,
        error_message: str,
    ) -> InvestigationRun:
        now = self._now_text()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE investigation_runs
                SET status = ?, error_code = ?, error_message = ?,
                    claimed_by = '', claim_token = '', claimed_at = '', heartbeat_at = '',
                    recovery_required = 0, completed_at = ?, updated_at = ?
                WHERE id = ? AND claim_token = ?
                  AND status IN ('RUNNING', 'REPORT_GENERATING')
                """,
                (
                    status.value,
                    error_code,
                    error_message[:4_000],
                    now,
                    now,
                    run_id,
                    claim_token,
                ),
            ).rowcount
        if updated != 1:
            raise InvalidStateTransitionError(f"transition to {status.value} rejected")
        return self.get_run_for_worker(run_id)

    def _owned_draft_row(
        self, connection: sqlite3.Connection, draft_id: str, principal: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM investigation_drafts
            WHERE id = ? AND owner_principal = ?
            """,
            (draft_id, principal),
        ).fetchone()
        if row is not None:
            return row
        exists = connection.execute(
            "SELECT 1 FROM investigation_drafts WHERE id = ?", (draft_id,)
        ).fetchone()
        if exists is not None:
            raise PrincipalAccessDeniedError(draft_id)
        raise DraftNotFoundError(draft_id)

    @staticmethod
    def _owned_run(
        connection: sqlite3.Connection,
        run_id: str,
        claim_token: str,
        status: RunStatus,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM investigation_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise RunNotFoundError(run_id)
        if str(row["claim_token"]) != claim_token or str(row["status"]) != status.value:
            raise InvalidStateTransitionError("worker does not own the Run transition")
        return row

    def _now_text(self) -> str:
        return self._datetime_text(self.clock())

    @staticmethod
    def _datetime_text(value: datetime) -> str:
        normalized = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return normalized.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _load_json(value: str) -> dict[str, Any]:
        loaded = json.loads(value)
        return loaded if isinstance(loaded, dict) else {}

    @classmethod
    def _draft(cls, row: sqlite3.Row) -> InvestigationDraft:
        record = dict(row)
        record["configuration"] = parse_draft_configuration(
            cls._load_json(record.pop("configuration_json"))
        )
        return InvestigationDraft.model_validate(record)

    @classmethod
    def _run(cls, row: sqlite3.Row) -> InvestigationRun:
        record = dict(row)
        record["confirmed_configuration"] = cls._load_json(
            record.pop("confirmed_configuration_json")
        )
        record["recovery_required"] = bool(record.get("recovery_required"))
        return InvestigationRun.model_validate(record)
