from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5
from typing import Callable

from backend.investigation_creation.execution_health import run_sql_transaction

from .config import settings
from .creator_url import account_identity_text, douyin_author_profile_url, douyin_numeric_user_id, douyin_sec_uid


DEFAULT_CONTROL = {
    "crawl_stop_requested": False,
    "crawl_epoch": 0,
    "analysis_paused": False,
    "analysis_stop_requested": False,
    "stop_all_requested": False,
    "failure": {},
}

LEGACY_OWNER_ID = "legacy-unassigned"

RECOVERABLE_STATUSES = {
    "queued",
    "running",
    "crawl_pausing",
    "stopping",
    "analysis_running",
    "analysis_pausing",
    "analysis_stopping",
    "analysis_paused",
}


JSON_FIELDS = {
    "items",
    "control",
    "library_ids",
    "capabilities",
    "lexicon_keywords",
    "rule_snapshot",
    "prompt_profile_snapshot",
    "geographic_plan",
    "upload_manifest",
    "requested_config",
    "effective_config",
}

JSON_OBJECT_FIELDS = {
    "control",
    "rule_snapshot",
    "prompt_profile_snapshot",
    "geographic_plan",
    "upload_manifest",
    "requested_config",
    "effective_config",
}

# Persisted inputs used to display the same title for a Job and its topic folder.
JOB_TITLE_COLUMNS = "display_name, input_type, input_filename, crawl_mode, creator_url, creator_id, keyword, lexicon_category"


JOB_SUMMARY_COLUMNS = ", ".join((
    "id",
    "owner_user_id",
    "status",
    "crawl_status",
    "analysis_status",
    "platform",
    "crawler_account_id",
    "crawler_account_display_name",
    "display_name",
    "crawl_mode",
    "keyword",
    "search_sort",
    "keyword_source",
    "lexicon_category",
    "library_ids",
    "capabilities",
    "scoring_template",
    "rule_snapshot",
    "lexicon_keywords",
    "prompt_profile_snapshot",
    "geographic_plan",
    "upload_manifest",
    "current_audit_config_revision_id",
    "creator_url",
    "creator_id",
    "start_page",
    "crawl_checkpoint_page",
    "crawl_checkpoint_keyword",
    "max_notes",
    "max_total_notes",
    "max_comments",
    "max_concurrency",
    "max_items_per_minute",
    "get_sub_comment",
    "analyze_limit",
    "auto_analyze",
    "run_crawler",
    "source_output_id",
    "analysis_batch_size",
    "input_type",
    "input_filename",
    "requested_config",
    "effective_config",
    "control",
    "error",
    "archived",
    "created_at",
    "updated_at",
))


class JobStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or (settings.data_dir / "audit_index.sqlite3")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        from backend.investigation_creation.execution_health import FencedConnection
        conn = sqlite3.connect(self.db_path, timeout=30, factory=FencedConnection)
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.row_factory = sqlite3.Row
            return conn
        except BaseException:
            conn.close()
            raise

    def _init_db(self) -> None:
        # The API and the persistent worker share this file. WAL lets short
        # worker commits finish while API status readers keep their snapshots.
        with closing(self._connect()) as connection:
            mode = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            if mode != "wal":
                raise RuntimeError("shared JobStore database requires WAL journal mode")
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL DEFAULT 'legacy-unassigned',
                    status TEXT NOT NULL,
                    crawl_status TEXT NOT NULL DEFAULT 'pending',
                    analysis_status TEXT NOT NULL DEFAULT 'pending',
                    platform TEXT,
                    crawler_account_id TEXT,
                    crawler_account_display_name TEXT,
                    display_name TEXT,
                    crawl_mode TEXT,
                    keyword TEXT,
                    search_sort TEXT NOT NULL DEFAULT 'general',
                    keyword_source TEXT,
                    lexicon_category TEXT,
                    library_ids TEXT NOT NULL DEFAULT '[]',
                    capabilities TEXT NOT NULL DEFAULT '[]',
                    scoring_template TEXT,
                    rule_snapshot TEXT NOT NULL DEFAULT '{}',
                    lexicon_keywords TEXT,
                    prompt_profile_snapshot TEXT NOT NULL DEFAULT '{}',
                    current_audit_config_revision_id TEXT,
                    creator_url TEXT,
                    creator_id TEXT,
                    start_page INTEGER,
                    crawl_checkpoint_page INTEGER,
                    crawl_checkpoint_keyword TEXT,
                    creator_checkpoint TEXT,
                    max_notes INTEGER,
                    max_total_notes INTEGER NOT NULL DEFAULT 5,
                    max_comments INTEGER,
                    max_concurrency INTEGER,
                    max_items_per_minute INTEGER NOT NULL DEFAULT 5,
                    get_sub_comment INTEGER,
                    analyze_limit INTEGER,
                    auto_analyze INTEGER NOT NULL DEFAULT 1,
                    run_crawler INTEGER,
                    source_output_id TEXT,
                    analysis_batch_size INTEGER,
                    input_type TEXT,
                    input_filename TEXT,
                    requested_config TEXT NOT NULL DEFAULT '{}',
                    effective_config TEXT NOT NULL DEFAULT '{}',
                    items TEXT NOT NULL DEFAULT '[]',
                    control TEXT NOT NULL,
                    error TEXT,
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS job_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    time TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT 'pipeline',
                    level TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    retryable INTEGER,
                    action TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs(job_id, id);
                CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs(updated_at);
                CREATE INDEX IF NOT EXISTS idx_jobs_owner_updated
                ON jobs(owner_user_id, updated_at);

                CREATE TABLE IF NOT EXISTS monitored_users (
                    id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL DEFAULT 'legacy-unassigned',
                    platform TEXT NOT NULL,
                    stable_key TEXT NOT NULL,
                    display_name TEXT,
                    profile_url TEXT,
                    raw_identity TEXT,
                    source_audit_result_id INTEGER,
                    source_job_id TEXT,
                    author_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(owner_user_id, platform, stable_key)
                );

                CREATE TABLE IF NOT EXISTS suspected_related_accounts (
                    id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL DEFAULT 'legacy-unassigned',
                    monitored_user_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    stable_key TEXT NOT NULL,
                    display_name TEXT,
                    profile_url TEXT,
                    raw_identity TEXT,
                    public_douyin_id TEXT,
                    sec_uid TEXT,
                    source_comment_id TEXT,
                    source_comment_text TEXT,
                    source_risk_content TEXT,
                    source_audit_result_id INTEGER,
                    source_job_id TEXT,
                    analysis_job_id TEXT,
                    analysis_status TEXT NOT NULL DEFAULT 'job_created',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(monitored_user_id, platform, stable_key)
                );

                CREATE INDEX IF NOT EXISTS idx_monitored_users_updated_at
                ON monitored_users(updated_at);

                CREATE INDEX IF NOT EXISTS idx_suspected_related_accounts_user
                ON suspected_related_accounts(monitored_user_id, updated_at);

                CREATE INDEX IF NOT EXISTS idx_suspected_related_accounts_analysis_job
                ON suspected_related_accounts(analysis_job_id);
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "owner_user_id" not in columns:
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN owner_user_id "
                    "TEXT NOT NULL DEFAULT 'legacy-unassigned'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_owner_updated "
                    "ON jobs(owner_user_id, updated_at)"
                )
            if "archived" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            if "prompt_profile_snapshot" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN prompt_profile_snapshot TEXT NOT NULL DEFAULT '{}'")
            if "display_name" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN display_name TEXT")
            if "library_ids" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN library_ids TEXT NOT NULL DEFAULT '[]'")
            if "capabilities" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN capabilities TEXT NOT NULL DEFAULT '[]'")
            if "scoring_template" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN scoring_template TEXT")
            if "rule_snapshot" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN rule_snapshot TEXT NOT NULL DEFAULT '{}'")
            if "current_audit_config_revision_id" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN current_audit_config_revision_id TEXT")
            if "crawler_account_id" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN crawler_account_id TEXT")
            if "crawler_account_display_name" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN crawler_account_display_name TEXT")
            if "max_items_per_minute" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN max_items_per_minute INTEGER NOT NULL DEFAULT 5")
            if "search_sort" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN search_sort TEXT NOT NULL DEFAULT 'general'")
            if "creator_checkpoint" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN creator_checkpoint TEXT")
            if "crawl_checkpoint_page" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN crawl_checkpoint_page INTEGER")
            if "crawl_checkpoint_keyword" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN crawl_checkpoint_keyword TEXT")
            if "crawl_status" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN crawl_status TEXT NOT NULL DEFAULT 'pending'")
            if "analysis_status" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN analysis_status TEXT NOT NULL DEFAULT 'pending'")
            if "geographic_plan" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN geographic_plan TEXT")
            if "upload_manifest" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN upload_manifest TEXT")
            if "requested_config" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN requested_config TEXT NOT NULL DEFAULT '{}'")
            if "effective_config" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN effective_config TEXT NOT NULL DEFAULT '{}'")
            if "auto_analyze" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN auto_analyze INTEGER NOT NULL DEFAULT 1")
            if "max_total_notes" not in columns:
                # Zero marks historical rows whose pre-cap collection semantics
                # must be derived from their mode, keyword count and max_notes.
                conn.execute("ALTER TABLE jobs ADD COLUMN max_total_notes INTEGER NOT NULL DEFAULT 0")

            self._migrate_monitored_user_ownership(conn)

            log_columns = {row["name"] for row in conn.execute("PRAGMA table_info(job_logs)").fetchall()}
            if "stage" not in log_columns:
                conn.execute("ALTER TABLE job_logs ADD COLUMN stage TEXT NOT NULL DEFAULT 'pipeline'")
            if "level" not in log_columns:
                conn.execute("ALTER TABLE job_logs ADD COLUMN level TEXT NOT NULL DEFAULT 'info'")
            if "reason" not in log_columns:
                conn.execute("ALTER TABLE job_logs ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
            if "error_code" not in log_columns:
                conn.execute("ALTER TABLE job_logs ADD COLUMN error_code TEXT NOT NULL DEFAULT ''")
            if "retryable" not in log_columns:
                conn.execute("ALTER TABLE job_logs ADD COLUMN retryable INTEGER")
            if "action" not in log_columns:
                conn.execute("ALTER TABLE job_logs ADD COLUMN action TEXT NOT NULL DEFAULT ''")

            related_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(suspected_related_accounts)").fetchall()
            }
            for column, definition in {
                "source_comment_text": "TEXT",
                "source_risk_content": "TEXT",
                "analysis_status": "TEXT NOT NULL DEFAULT 'job_created'",
                "public_douyin_id": "TEXT",
                "sec_uid": "TEXT",
            }.items():
                if column not in related_columns:
                    conn.execute(f"ALTER TABLE suspected_related_accounts ADD COLUMN {column} {definition}")
            self._init_monitored_topic_sources(conn)

    @staticmethod
    def _init_monitored_topic_sources(conn: sqlite3.Connection) -> None:
        # The preceding ownership migration holds a write transaction. Bootstrap
        # the source ledger once, including only historically attributable jobs.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='monitored_topic_sources'").fetchone():
            return
        conn.execute("""
            CREATE TABLE monitored_topic_sources (
                owner_user_id TEXT NOT NULL, monitored_user_id TEXT NOT NULL, title TEXT NOT NULL,
                source_job_id TEXT NOT NULL, source_job_title TEXT NOT NULL,
                source_result_id INTEGER NOT NULL, source_comment_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(owner_user_id, monitored_user_id, title, source_job_id, source_result_id, source_comment_id)
            )""")
        conn.execute("""CREATE INDEX idx_monitored_topic_job
            ON monitored_topic_sources(owner_user_id, source_job_id, updated_at DESC)""")
        origins = conn.execute(f"""
            WITH origins(owner, account, job, result, comment, touched) AS (
                SELECT owner_user_id, id, source_job_id, source_audit_result_id, '', updated_at FROM monitored_users
                UNION ALL
                SELECT owner_user_id, monitored_user_id, source_job_id, source_audit_result_id,
                       source_comment_id, updated_at FROM suspected_related_accounts
            )
            SELECT o.*, {JOB_TITLE_COLUMNS} FROM origins o
            JOIN jobs j ON j.id=o.job AND j.owner_user_id=o.owner
        """)
        for source in origins:
            title = JobStore.display_title(dict(source))
            conn.execute("""
                INSERT OR IGNORE INTO monitored_topic_sources
                (owner_user_id, monitored_user_id, title, source_job_id, source_job_title,
                 source_result_id, source_comment_id, updated_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (source["owner"], source["account"], title, source["job"], title,
                 source["result"] or 0, source["comment"] or "", source["touched"]))

    @staticmethod
    def _migrate_monitored_user_ownership(conn: sqlite3.Connection) -> None:
        """Make focus-user identity tenant scoped while preserving legacy rows."""
        monitored_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(monitored_users)").fetchall()
        }
        if "owner_user_id" not in monitored_columns:
            conn.executescript(
                """
                ALTER TABLE monitored_users RENAME TO monitored_users_legacy_owner;
                CREATE TABLE monitored_users (
                    id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL DEFAULT 'legacy-unassigned',
                    platform TEXT NOT NULL,
                    stable_key TEXT NOT NULL,
                    display_name TEXT,
                    profile_url TEXT,
                    raw_identity TEXT,
                    source_audit_result_id INTEGER,
                    source_job_id TEXT,
                    author_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(owner_user_id, platform, stable_key)
                );
                INSERT INTO monitored_users (
                    id, owner_user_id, platform, stable_key, display_name,
                    profile_url, raw_identity, source_audit_result_id,
                    source_job_id, author_json, created_at, updated_at
                )
                SELECT id, 'legacy-unassigned', platform, stable_key,
                       display_name, profile_url, raw_identity,
                       source_audit_result_id, source_job_id, author_json,
                       created_at, updated_at
                FROM monitored_users_legacy_owner;
                DROP TABLE monitored_users_legacy_owner;
                """
            )
        related_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(suspected_related_accounts)"
            ).fetchall()
        }
        if "owner_user_id" not in related_columns:
            conn.execute(
                "ALTER TABLE suspected_related_accounts ADD COLUMN "
                "owner_user_id TEXT NOT NULL DEFAULT 'legacy-unassigned'"
            )
        conn.execute(
            """
            UPDATE suspected_related_accounts
            SET owner_user_id = COALESCE(
                (SELECT m.owner_user_id FROM monitored_users m
                 WHERE m.id = suspected_related_accounts.monitored_user_id),
                'legacy-unassigned'
            )
            WHERE owner_user_id = 'legacy-unassigned'
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_monitored_users_owner_updated "
            "ON monitored_users(owner_user_id, updated_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_related_accounts_owner_user "
            "ON suspected_related_accounts(owner_user_id, monitored_user_id)"
        )

    def create(self, *, job_id: str | None = None, **kwargs) -> dict:
        with self._lock, self._connect() as conn:
            now = datetime.now().isoformat(timespec="seconds")
            resolved_job_id = str(job_id or "").strip() or uuid4().hex[:12]
            job = {
                "id": resolved_job_id,
                "owner_user_id": str(
                    kwargs.pop("owner_user_id", "") or LEGACY_OWNER_ID
                ).strip(),
                "status": "queued",
                "crawl_status": "queued" if kwargs.get("run_crawler") else "skipped",
                "analysis_status": (
                    "queued"
                    if kwargs.get("auto_analyze", True) and int(kwargs.get("analyze_limit") or 0) > 0
                    else "pending"
                ),
                "created_at": now,
                "updated_at": now,
                "logs": [],
                "items": [],
                "control": dict(DEFAULT_CONTROL),
                **kwargs,
            }
            conn.execute(
                """
                INSERT INTO jobs (
                    id, owner_user_id, status, crawl_status, analysis_status, platform, crawler_account_id, crawler_account_display_name,
                    display_name, crawl_mode, keyword, search_sort, keyword_source, lexicon_category,
                    library_ids, capabilities, scoring_template, rule_snapshot,
                    lexicon_keywords, prompt_profile_snapshot, geographic_plan, upload_manifest, current_audit_config_revision_id,
                    creator_url, creator_id, start_page, crawl_checkpoint_page, crawl_checkpoint_keyword, max_notes,
                    max_total_notes, max_comments, max_concurrency, max_items_per_minute,
                    get_sub_comment, analyze_limit, auto_analyze, run_crawler,
                    source_output_id, analysis_batch_size, input_type, input_filename,
                    requested_config, effective_config, items, control,
                    error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["id"],
                    job["owner_user_id"],
                    job["status"],
                    job["crawl_status"],
                    job["analysis_status"],
                    job.get("platform"),
                    job.get("crawler_account_id"),
                    job.get("crawler_account_display_name"),
                    job.get("display_name"),
                    job.get("crawl_mode"),
                    job.get("keyword"),
                    job.get("search_sort") or "general",
                    job.get("keyword_source"),
                    job.get("lexicon_category"),
                    json.dumps(job.get("library_ids") or [], ensure_ascii=False),
                    json.dumps(job.get("capabilities") or [], ensure_ascii=False),
                    job.get("scoring_template"),
                    json.dumps(job.get("rule_snapshot") or {}, ensure_ascii=False),
                    json.dumps(job.get("lexicon_keywords") or [], ensure_ascii=False),
                    json.dumps(job.get("prompt_profile_snapshot") or {}, ensure_ascii=False),
                    json.dumps(job["geographic_plan"], ensure_ascii=False) if job.get("geographic_plan") is not None else None,
                    json.dumps(job["upload_manifest"], ensure_ascii=False) if job.get("upload_manifest") is not None else None,
                    job.get("current_audit_config_revision_id"),
                    job.get("creator_url"),
                    job.get("creator_id"),
                    job.get("start_page"),
                    job.get("crawl_checkpoint_page"),
                    job.get("crawl_checkpoint_keyword"),
                    job.get("max_notes"),
                    job.get("max_total_notes")
                    or job.get("analyze_limit")
                    or job.get("max_notes")
                    or 5,
                    job.get("max_comments"),
                    job.get("max_concurrency"),
                    job.get("max_items_per_minute", 5),
                    1 if job.get("get_sub_comment") else 0,
                    job.get("analyze_limit"),
                    1 if job.get("auto_analyze", True) else 0,
                    1 if job.get("run_crawler") else 0,
                    job.get("source_output_id"),
                    job.get("analysis_batch_size"),
                    job.get("input_type"),
                    job.get("input_filename"),
                    json.dumps(job.get("requested_config") or {}, ensure_ascii=False),
                    json.dumps(job.get("effective_config") or {}, ensure_ascii=False),
                    json.dumps(job.get("items") or [], ensure_ascii=False),
                    json.dumps(job.get("control") or DEFAULT_CONTROL, ensure_ascii=False),
                    job.get("error"),
                    job["created_at"],
                    job["updated_at"],
                ),
            )
            return job

    def get(self, job_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return None
            return self._row_to_job(conn, row)

    def get_summary(self, job_id: str, *, log_limit: int = 8) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT {JOB_SUMMARY_COLUMNS} FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_job(conn, row, log_limit=log_limit)

    def exists(self, job_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return row is not None

    def list(
        self,
        include_archived: bool = False,
        *,
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> list[dict]:
        with self._lock, self._connect() as conn:
            predicates = []
            parameters: list[object] = []
            if not include_archived:
                predicates.append("archived = 0")
            if owner_user_id is not None:
                granted = tuple(str(item) for item in granted_job_ids if str(item))
                if granted:
                    placeholders = ",".join("?" for _ in granted)
                    predicates.append(
                        f"(owner_user_id = ? OR id IN ({placeholders}))"
                    )
                    parameters.extend((owner_user_id, *granted))
                else:
                    predicates.append("owner_user_id = ?")
                    parameters.append(owner_user_id)
            where = f"WHERE {' AND '.join(predicates)}" if predicates else ""
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC",
                parameters,
            ).fetchall()
            return [self._row_to_job(conn, row) for row in rows]

    def list_summaries(
        self,
        include_archived: bool = False,
        *,
        log_limit: int = 8,
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> list[dict]:
        with self._lock, self._connect() as conn:
            predicates = []
            parameters: list[object] = []
            if not include_archived:
                predicates.append("archived = 0")
            if owner_user_id is not None:
                granted = tuple(str(item) for item in granted_job_ids if str(item))
                if granted:
                    placeholders = ",".join("?" for _ in granted)
                    predicates.append(
                        f"(owner_user_id = ? OR id IN ({placeholders}))"
                    )
                    parameters.extend((owner_user_id, *granted))
                else:
                    predicates.append("owner_user_id = ?")
                    parameters.append(owner_user_id)
            where = f"WHERE {' AND '.join(predicates)}" if predicates else ""
            rows = conn.execute(
                f"SELECT {JOB_SUMMARY_COLUMNS} FROM jobs {where} ORDER BY created_at DESC",
                parameters,
            ).fetchall()
            return [self._row_to_job(conn, row, log_limit=log_limit) for row in rows]

    def list_policy_references(
        self,
        *,
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> list[dict]:
        """Return the small job projection used by the configuration center."""
        with self._lock, self._connect() as conn:
            granted = tuple(str(item) for item in granted_job_ids if str(item))
            grant_sql = ""
            parameters: list[object] = [owner_user_id, owner_user_id]
            if owner_user_id is not None and granted:
                placeholders = ",".join("?" for _ in granted)
                grant_sql = f" OR j.id IN ({placeholders})"
                parameters.extend(granted)
            rows = conn.execute(
                f"""
                SELECT
                    j.id,
                    j.owner_user_id,
                    j.display_name,
                    j.keyword,
                    j.input_filename,
                    j.status,
                    j.created_at,
                    j.updated_at,
                    r.source_policy_id
                FROM jobs j
                LEFT JOIN task_audit_config_revisions r
                    ON r.id = j.current_audit_config_revision_id
                WHERE j.archived = 0
                  AND (? IS NULL OR j.owner_user_id = ?{grant_sql})
                ORDER BY j.created_at DESC
                """,
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

    def update(self, job_id: str, **kwargs) -> None:
        if "upload_manifest" in kwargs:
            raise ValueError("upload_manifest is immutable after job creation")
        if not kwargs:
            return
        status = str(kwargs.get("status") or "")
        if status == "failed":
            kwargs.setdefault("crawl_status", "failed")
            kwargs.setdefault("analysis_status", "failed")
        elif status == "crawl_paused":
            kwargs.setdefault("crawl_status", "stopped")
        elif status == "analysis_stopped":
            kwargs.setdefault("analysis_status", "stopped")
        elif status == "analysis_paused":
            kwargs.setdefault("analysis_status", "paused")
        elif status == "completed":
            # Compatibility for callers that report only an overall terminal
            # state. Phase-aware resume paths always pass their preserved crawl
            # phase explicitly, so a paused crawl is not rewritten here.
            kwargs.setdefault("crawl_status", "completed")
            kwargs.setdefault("analysis_status", "completed")
        allowed = {
            "status",
            "crawl_status",
            "analysis_status",
            "items",
            "error",
            "platform",
            "crawler_account_id",
            "crawler_account_display_name",
            "display_name",
            "crawl_mode",
            "keyword",
            "search_sort",
            "keyword_source",
            "lexicon_category",
            "library_ids",
            "capabilities",
            "scoring_template",
            "rule_snapshot",
            "lexicon_keywords",
            "prompt_profile_snapshot",
            "geographic_plan",
            "current_audit_config_revision_id",
            "creator_url",
            "creator_id",
            "start_page",
            "crawl_checkpoint_page",
            "crawl_checkpoint_keyword",
            "max_notes",
            "max_total_notes",
            "max_comments",
            "max_concurrency",
            "max_items_per_minute",
            "get_sub_comment",
            "analyze_limit",
            "auto_analyze",
            "run_crawler",
            "source_output_id",
            "analysis_batch_size",
            "input_type",
            "input_filename",
            "requested_config",
            "effective_config",
        }
        now = datetime.now().isoformat(timespec="seconds")
        fields = []
        values = []
        for key, value in kwargs.items():
            if key == "collection_recovery":
                from .collection_recovery_reporting import validate_recovery_summary
                summary = validate_recovery_summary(value)
                # Merge only this field in the same statement as terminal status;
                # never replace a concurrent user's stop/pause control snapshot.
                fields.append("control = json_set(COALESCE(control, '{}'), '$.collection_recovery', json(?))")
                values.append(json.dumps(summary, ensure_ascii=False))
                continue
            if key not in allowed:
                continue
            fields.append(f"{key} = ?")
            values.append(self._to_db_value(key, value))
        fields.append("updated_at = ?")
        values.append(now)
        values.append(job_id)
        def write(conn):
            conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", values)

        run_sql_transaction(self._connect, write, lock=self._lock,
                            reason="job_database")

    def advance_creator_checkpoint(self, job_id: str, epoch: int, previous: str, updated: str) -> None:
        """Fence a completed page to the task attempt that actually ingested it."""
        def write(conn):
            changed = conn.execute(
                """UPDATE jobs SET creator_checkpoint = ? WHERE id = ?
                   AND COALESCE(creator_checkpoint, '') = ?
                   AND COALESCE(json_extract(control, '$.crawl_epoch'), 0) = ?""",
                (updated, job_id, previous, epoch),
            )
            if changed.rowcount != 1:
                raise RuntimeError("主页续抓断点已变更，请重新读取任务进度")

        run_sql_transaction(self._connect, write, lock=self._lock,
                            reason="job_database")

    def control(self, job_id: str) -> dict:
        job = self.get(job_id)
        if not job:
            raise KeyError(job_id)
        return dict(job.get("control") or DEFAULT_CONTROL)

    def update_control(self, job_id: str, **kwargs) -> dict:
        def write(conn):
            row = conn.execute("SELECT control FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            control = self._normalize_control(row["control"])
            control.update(kwargs)
            now = datetime.now().isoformat(timespec="seconds")
            conn.execute(
                "UPDATE jobs SET control = ?, updated_at = ? WHERE id = ?",
                (json.dumps(control, ensure_ascii=False), now, job_id),
            )
            return dict(control)

        return run_sql_transaction(self._connect, write, lock=self._lock,
                                   reason="job_database")

    def log(
        self,
        job_id: str,
        message: str,
        *,
        stage: str = "",
        level: str = "",
        reason: str = "",
        error_code: str = "",
        retryable: bool | None = None,
        action: str = "",
    ) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        inferred_stage, inferred_level = self._classify_log(message)
        normalized_level = str(level or "").strip().lower()
        if normalized_level == "warn":
            normalized_level = "warning"
        if normalized_level not in {"info", "warning", "error"}:
            normalized_level = inferred_level
        default_reason = ""
        default_error_code = ""
        default_retryable: bool | None = None
        default_action = ""
        if normalized_level == "warning":
            (
                default_reason,
                default_error_code,
                default_retryable,
                default_action,
            ) = self._warning_metadata(message)
        resolved_retryable = default_retryable if retryable is None else retryable
        def write(conn):
            conn.execute(
                """INSERT INTO job_logs (
                       job_id, time, stage, level, message,
                       reason, error_code, retryable, action
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id,
                    now,
                    stage or inferred_stage,
                    normalized_level,
                    message,
                    str(reason or default_reason),
                    str(error_code or default_error_code),
                    None if resolved_retryable is None else int(resolved_retryable),
                    str(action or default_action),
                ),
            )
            conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job_id))

        run_sql_transaction(self._connect, write, lock=self._lock,
                            reason="job_database")

    def archive(self, job_id: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET archived = 1, updated_at = ? WHERE id = ?",
                (now, job_id),
            )

    def recover_interrupted_jobs(self, *, is_worker_managed: Callable[[str], bool] | None = None) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        placeholders = ",".join("?" for _ in RECOVERABLE_STATUSES)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT id, status, crawl_status, analysis_status FROM jobs "
                f"WHERE archived = 0 AND status IN ({placeholders})",
                tuple(RECOVERABLE_STATUSES),
            ).fetchall()
            recovered = 0
            for row in rows:
                if is_worker_managed is not None and is_worker_managed(row["id"]):
                    continue
                crawl_status = str(row["crawl_status"] or "pending")
                analysis_status = str(row["analysis_status"] or "pending")
                active_phases = {"queued", "running", "pausing", "stopping"}
                if (
                    row["status"] == "analysis_paused"
                    and crawl_status not in active_phases
                    and analysis_status not in active_phases
                ):
                    # A settled user pause survives a service restart unchanged.
                    continue
                control = json.dumps(dict(DEFAULT_CONTROL), ensure_ascii=False)
                if crawl_status in {"queued", "running", "pausing", "stopping"}:
                    crawl_status = "interrupted"
                if analysis_status in {"queued", "running", "pausing", "stopping"}:
                    analysis_status = "pending"
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'interrupted', crawl_status = ?, analysis_status = ?,
                        control = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (crawl_status, analysis_status, control, now, row["id"]),
                )
                conn.execute(
                    "INSERT INTO job_logs (job_id, time, stage, level, message) VALUES (?, ?, ?, ?, ?)",
                    (
                        row["id"],
                        now,
                        "recovery",
                        "warning",
                        f"服务启动恢复：任务从 {row['status']} 标记为已中断，可执行补分析。",
                    ),
                )
                recovered += 1
            return recovered

    def upsert_monitored_user_from_audit_result(
        self, audit_result: dict, *, owner_user_id: str = LEGACY_OWNER_ID,
        topic_title: str | None = None,
    ) -> dict:
        owner = str(owner_user_id or "").strip()
        if not owner:
            raise ValueError("owner_user_id is required")
        author = audit_result.get("author") if isinstance(audit_result.get("author"), dict) else {}
        platform = self._normalize_platform_label(
            self._first_text(audit_result.get("platform"), author.get("platform"))
        )
        display_name = self._first_text(
            author.get("nickname"),
            author.get("user_unique_id"),
            author.get("short_user_id"),
            author.get("user_id"),
            author.get("sec_uid"),
            audit_result.get("author_key"),
            "未知账号",
        )
        profile_url = self.author_profile_url(platform, author)
        raw_identity = account_identity_text(
            douyin_sec_uid(author.get("sec_uid")) if platform == "dy" else author.get("sec_uid"),
            douyin_numeric_user_id(author.get("user_id")) if platform == "dy" else author.get("user_id"),
            author.get("user_unique_id"),
            author.get("short_user_id"),
        )
        result_id = int(audit_result.get("audit_result_id") or audit_result.get("id") or 0) or None
        stable_key = self._stable_account_key(
            platform=platform,
            profile_url=profile_url,
            raw_identity=raw_identity,
            display_name="",
        )
        if not raw_identity and not profile_url:
            if not result_id:
                raise ValueError("audit result has no stable author identity")
            stable_key = f"source-result:{result_id}"
        if not platform or not stable_key:
            raise ValueError("audit result has no stable author identity")

        source_job_id = self._first_text(audit_result.get("job_id"))
        now = datetime.now().isoformat(timespec="seconds")

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            monitored_id = self._upsert_monitored_user(
                conn,
                owner_user_id=owner,
                platform=platform,
                stable_key=stable_key,
                display_name=display_name,
                profile_url=profile_url,
                raw_identity=raw_identity,
                source_audit_result_id=result_id,
                source_job_id=source_job_id,
                author=author,
                now=now,
            )
            folder = self._save_topic_source(conn, owner, monitored_id, source_job_id, result_id, "", topic_title)
            row = conn.execute("SELECT * FROM monitored_users WHERE id = ?", (monitored_id,)).fetchone()
            return {**self._row_to_monitored_user(conn, row), "folder": folder}

    def upsert_comment_user_relation(
        self,
        *,
        analysis_job_id: str,
        relation_context: dict,
        parent_audit_result: dict,
        owner_user_id: str = LEGACY_OWNER_ID,
        topic_title: str | None = None,
    ) -> dict:
        owner = str(owner_user_id or "").strip()
        if not owner:
            raise ValueError("owner_user_id is required")
        if (relation_context or {}).get("source") != "comment_user_analysis":
            return {}

        author = parent_audit_result.get("author") if isinstance(parent_audit_result.get("author"), dict) else {}
        parent_platform = self._normalize_platform_label(
            parent_audit_result.get("platform") or author.get("platform")
        )
        parent_display_name = self._first_text(
            author.get("nickname"),
            author.get("user_unique_id"),
            author.get("short_user_id"),
            author.get("user_id"),
            author.get("sec_uid"),
            parent_audit_result.get("author_key"),
            "未知账号",
        )
        parent_profile_url = self.author_profile_url(parent_platform, author)
        parent_raw_identity = account_identity_text(
            douyin_sec_uid(author.get("sec_uid")) if parent_platform == "dy" else author.get("sec_uid"),
            douyin_numeric_user_id(author.get("user_id")) if parent_platform == "dy" else author.get("user_id"),
            author.get("user_unique_id"),
            author.get("short_user_id"),
        )
        parent_result_id = int(parent_audit_result.get("audit_result_id") or parent_audit_result.get("id") or 0) or None
        parent_stable_key = self._stable_account_key(
            platform=parent_platform,
            profile_url=parent_profile_url,
            raw_identity=parent_raw_identity,
            display_name="",
        )
        if not parent_raw_identity and not parent_profile_url:
            if not parent_result_id:
                raise ValueError("parent audit result has no stable author identity")
            parent_stable_key = f"source-result:{parent_result_id}"
        if not parent_platform or not parent_stable_key:
            raise ValueError("parent audit result has no stable author identity")

        comment_id = self._first_text(relation_context.get("source_comment_id"))
        if not comment_id:
            raise ValueError("relation_context.source_comment_id is required")
        source_comment = self._find_source_comment(parent_audit_result, comment_id)
        if not source_comment:
            raise ValueError("source comment was not found in parent audit result")
        suspect_platform = self._normalize_platform_label(parent_platform)
        suspect_display_name = self._first_text(
            source_comment.get("nickname"),
            source_comment.get("user_unique_id"),
            source_comment.get("short_user_id"),
            source_comment.get("user_id"),
            "评论者",
        )
        suspect_sec_uid = (douyin_sec_uid(source_comment.get("sec_uid")) if suspect_platform == "dy"
                           else account_identity_text(source_comment.get("sec_uid")))
        suspect_public_douyin_id = self._public_douyin_id(source_comment, suspect_platform)
        suspect_profile_url = self.author_profile_url("dy", source_comment) if suspect_platform == "dy" else ""
        suspect_raw_identity = account_identity_text(
            suspect_sec_uid,
            source_comment.get("user_unique_id"),
            source_comment.get("short_user_id"),
            douyin_numeric_user_id(source_comment.get("user_id")) if suspect_platform == "dy" else source_comment.get("user_id"),
        )
        suspect_stable_key = self._stable_account_key(
            platform=suspect_platform,
            profile_url=suspect_profile_url,
            raw_identity=suspect_raw_identity,
            display_name="",
        )
        if not suspect_raw_identity and not suspect_profile_url:
            if not parent_result_id:
                raise ValueError("source comment requires a parent audit result ID")
            suspect_stable_key = f"source-comment:{parent_result_id}:{comment_id}"
        if not suspect_platform or not suspect_stable_key:
            raise ValueError("relation_context has no stable suspect identity")

        parent_job_id = self._first_text(parent_audit_result.get("job_id"))
        source_comment_text = self._first_text(
            source_comment.get("content"),
            source_comment.get("text"),
            relation_context.get("source_comment_text"),
        )
        source_risk_content = self._first_text(
            relation_context.get("source_risk_content"),
            source_comment_text,
            parent_audit_result.get("summary"),
            parent_audit_result.get("title"),
        )
        now = datetime.now().isoformat(timespec="seconds")

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            monitored_id = self._upsert_monitored_user(
                conn,
                owner_user_id=owner,
                platform=parent_platform,
                stable_key=parent_stable_key,
                display_name=parent_display_name,
                profile_url=parent_profile_url,
                raw_identity=parent_raw_identity,
                source_audit_result_id=parent_result_id,
                source_job_id=parent_job_id,
                author=author,
                now=now,
            )
            related_id = self._upsert_related_account(
                conn,
                owner_user_id=owner,
                monitored_user_id=monitored_id,
                platform=suspect_platform,
                stable_key=suspect_stable_key,
                display_name=suspect_display_name,
                profile_url=suspect_profile_url,
                raw_identity=suspect_raw_identity,
                public_douyin_id=suspect_public_douyin_id,
                sec_uid=suspect_sec_uid,
                source_comment_id=comment_id,
                source_comment_text=source_comment_text,
                source_risk_content=source_risk_content,
                source_audit_result_id=parent_result_id,
                source_job_id=parent_job_id,
                analysis_job_id=analysis_job_id,
                analysis_status="job_created" if analysis_job_id else "linked",
                now=now,
            )
            return {
                "monitored_user_id": monitored_id,
                "related_account_id": related_id,
                "folder": self._save_topic_source(conn, owner, monitored_id, parent_job_id,
                                                  parent_result_id, comment_id, topic_title),
            }

    @staticmethod
    def _topic_id(owner: str, title: str) -> str:
        return uuid5(NAMESPACE_URL, json.dumps([owner, title])).hex

    @classmethod
    def display_title(cls, job: dict) -> str:
        if job.get("input_type") == "local_video":
            fields = ("input_filename", "keyword")
        elif job.get("crawl_mode") == "creator":
            fields = ("creator_url", "creator_id")
        else:
            fields = ("keyword", "lexicon_category")
        return cls._first_text(job.get("display_name"), *(job.get(field) for field in fields), "未命名任务")

    @staticmethod
    def _topic_defaults(conn: sqlite3.Connection, owner: str, job_id: str) -> tuple[str, str]:
        if not job_id:
            return "", ""
        job = conn.execute(f"SELECT {JOB_TITLE_COLUMNS} FROM jobs WHERE id=?", (job_id,)).fetchone()
        task = JobStore.display_title(dict(job)) if job else ""
        last = conn.execute("""SELECT title FROM monitored_topic_sources
            WHERE owner_user_id=? AND source_job_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (owner, job_id)).fetchone()
        return task, last["title"] if last else task

    def _save_topic_source(
        self, conn: sqlite3.Connection, owner: str, account_id: str, job_id: str,
        result_id: int | None, comment_id: str, requested_title: str | None,
    ) -> dict[str, str]:
        task, default = self._topic_defaults(conn, owner, job_id)
        # Omitting the key reuses the task's last choice. Explicit blank means
        # use the full task name, including after a previous custom choice.
        title = default if requested_title is None else (requested_title.strip() or task)
        if not title:
            return {"id": "unknown", "title": "来源待确认"}
        conn.execute("""INSERT INTO monitored_topic_sources
            (owner_user_id, monitored_user_id, title, source_job_id, source_job_title,
             source_result_id, source_comment_id, updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(owner_user_id, monitored_user_id, title, source_job_id, source_result_id, source_comment_id)
            DO UPDATE SET updated_at=excluded.updated_at""",
            (owner, account_id, title, job_id, task, result_id or 0, comment_id, datetime.now().isoformat(timespec="microseconds")))
        return {"id": self._topic_id(owner, title), "title": title}

    def list_monitored_user_folders(
        self, *, owner: str | None, principal_id: str, job_owner: str | None,
        granted_jobs: tuple[str, ...], source_job_id: str = "",
    ) -> dict:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            task, default = self._topic_defaults(conn, principal_id, source_job_id)
            # Project only sources from jobs still visible to the current principal.
            rows = conn.execute("""
                WITH visible AS (
                    SELECT DISTINCT s.owner_user_id, s.monitored_user_id, s.title,
                        CASE WHEN json_valid(j.geographic_plan) THEN
                          CASE WHEN json_extract(j.geographic_plan,'$.validation_origin')='confirmed_run'
                            AND json_extract(j.geographic_plan,'$.inputs.configuration.relevance_scope_state.status')='resolved'
                          THEN json_extract(j.geographic_plan,'$.inputs.configuration.relevance_scope_state.target.name') END
                        END AS region
                    FROM monitored_topic_sources s JOIN jobs j ON j.id=s.source_job_id
                    WHERE (? IS NULL OR s.owner_user_id=?) AND
                          (? IS NULL OR j.owner_user_id=? OR j.id IN (SELECT value FROM json_each(?)))
                )
                SELECT m.id, m.owner_user_id, v.title, v.region
                FROM monitored_users m LEFT JOIN visible v
                ON v.monitored_user_id=m.id AND v.owner_user_id=m.owner_user_id
                WHERE (? IS NULL OR m.owner_user_id=?) ORDER BY v.title, m.updated_at DESC, m.id
            """, (owner, owner, job_owner, job_owner, json.dumps(granted_jobs), owner, owner))
            folders = {}
            for row in rows:
                title = row["title"]
                key = (row["owner_user_id"], title) if title else ("", "")
                if key not in folders:
                    folders[key] = {"id": self._topic_id(*key) if title else "unknown",
                                    "title": title or "来源待确认", "members": {}, "regions": set()}
                group = folders[key]
                group["members"][row["id"]] = None
                if isinstance(row["region"], str) and row["region"].strip():
                    group["regions"].add(row["region"].strip())
            items = [{"id": group["id"], "title": group["title"], "region": "、".join(sorted(group["regions"])),
                      "members": list(group["members"])} for group in folders.values()]
            items.sort(key=lambda item: (item["id"] == "unknown", item["title"], item["id"]))
            return {"items": items, "task_title": task, "default_title": default}

    def get_monitored_user(
        self, monitored_user_id: str, *, owner_user_id: str | None
    ) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM monitored_users WHERE id = ? AND (? IS NULL OR owner_user_id = ?)",
                (monitored_user_id, owner_user_id, owner_user_id),
            ).fetchone()
            return self._row_to_monitored_user(conn, row) if row else None

    def list_monitored_users(
        self, *, owner_user_id: str | None = None
    ) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM monitored_users
                WHERE (? IS NULL OR owner_user_id = ?)
                ORDER BY updated_at DESC, created_at DESC
                """,
                (owner_user_id, owner_user_id),
            ).fetchall()
            return [self._row_to_monitored_user(conn, row) for row in rows]

    def _match_douyin_monitored_user(self, conn, owner, author, profile_url, stable_key, result_id, job_id):
        numeric_id = douyin_numeric_user_id(author.get("user_id"))
        profile_id = profile_url.rsplit("/", 1)[-1] if profile_url else ""
        public_number = douyin_numeric_user_id(self._public_douyin_id(author, "dy"))
        legacy_key = stable_key
        if profile_id:
            stable_key = f"sec_uid:{profile_id}"
        elif numeric_id:
            # A public Douyin handle may also consist entirely of digits.
            stable_key = f"user_id:{numeric_id}"
        elif public_number and stable_key == f"id:{public_number}":
            stable_key = f"public_id:{public_number}"

        if result_id and job_id:
            # The preserved source assignment survives newer observations replacing
            # monitored_users.source_audit_result_id. Replaying it must keep its folder member.
            assigned = conn.execute("""
                SELECT m.* FROM monitored_users m WHERE m.owner_user_id=? AND m.platform='dy'
                  AND m.id IN (SELECT monitored_user_id FROM monitored_topic_sources
                               WHERE owner_user_id=? AND source_job_id=? AND source_result_id=?)
                LIMIT 2
            """, (owner, owner, job_id, result_id)).fetchall()
            if len(assigned) == 1:
                row = assigned[0]
                previous = self._loads_json(row["author_json"], {})
                previous = previous if isinstance(previous, dict) else {}
                prior_profile = douyin_author_profile_url(previous, row["profile_url"])
                prior_id = douyin_numeric_user_id(previous.get("user_id"))
                if not (profile_url and prior_profile and profile_url != prior_profile
                        or numeric_id and prior_id and numeric_id != prior_id):
                    return row, row["stable_key"]

        candidates = conn.execute("""
            SELECT * FROM monitored_users
            WHERE owner_user_id=? AND platform='dy' AND (
                stable_key IN (?, ?) OR source_audit_result_id=? OR profile_url=NULLIF(?, '')
                OR CASE WHEN json_valid(author_json) THEN (
                    TRIM(CAST(json_extract(author_json, '$.user_id') AS TEXT))=NULLIF(?, '')
                    OR TRIM(json_extract(author_json, '$.sec_uid'))=NULLIF(?, '')
                ) END
            )
            ORDER BY (stable_key=?) DESC, created_at, id
        """, (owner, stable_key, legacy_key, result_id, profile_url, numeric_id, profile_id, stable_key))
        exact_source = None
        exact_key = None
        numeric_matches = []
        profiles = {profile_url} if profile_url else set()
        for row in candidates:
            previous = self._loads_json(row["author_json"], {})
            previous = previous if isinstance(previous, dict) else {}
            known_profile = douyin_author_profile_url(previous, row["profile_url"])
            known_id = douyin_numeric_user_id(previous.get("user_id"))
            if profile_url and profile_url == known_profile:
                return row, stable_key
            if numeric_id and numeric_id == known_id:
                numeric_matches.append(row)
                if known_profile:
                    profiles.add(known_profile)
            if profile_url and known_profile and profile_url != known_profile:
                continue
            if known_id and numeric_id and known_id != numeric_id:
                continue
            if result_id and row["source_audit_result_id"] == result_id:
                exact_source = row
            if not numeric_id and (row["stable_key"] == stable_key or (
                    public_number and row["stable_key"] == legacy_key and not known_id
                    and self._public_douyin_id(previous, "dy") == public_number)):
                if exact_key is None:
                    exact_key = row

        if numeric_id and not profile_url and len(profiles) > 1:
            if exact_source is not None:
                return exact_source, exact_source["stable_key"]
            if not result_id:
                raise ValueError("ambiguous numeric author identity requires a source result")
            return None, f"source-result:{result_id}"
        if exact_source is not None:
            return exact_source, stable_key
        if numeric_matches and len(profiles) <= 1:
            return numeric_matches[0], stable_key
        return exact_key, stable_key

    def _upsert_monitored_user(
        self,
        conn: sqlite3.Connection,
        *,
        owner_user_id: str,
        platform: str,
        stable_key: str,
        display_name: str,
        profile_url: str,
        raw_identity: str,
        source_audit_result_id: int | None,
        source_job_id: str,
        author: dict,
        now: str,
    ) -> str:
        if platform == "dy":
            row, stable_key = self._match_douyin_monitored_user(
                conn, owner_user_id, author, profile_url, stable_key, source_audit_result_id, source_job_id)
        else:
            row = conn.execute(
                "SELECT * FROM monitored_users WHERE owner_user_id=? AND platform=? AND stable_key=?",
                (owner_user_id, platform, stable_key),
            ).fetchone()
        if row:
            if platform == "dy":
                # A fresh source may omit identifiers verified by an earlier one.
                previous = self._loads_json(row["author_json"], {})
                previous = previous if isinstance(previous, dict) else {}
                author = dict(author)
                for field, normalize in (("sec_uid", douyin_sec_uid), ("user_id", douyin_numeric_user_id),
                                         ("user_unique_id", account_identity_text), ("short_user_id", account_identity_text)):
                    if not normalize(author.get(field)) and normalize(previous.get(field)):
                        author[field] = previous[field]
                if not profile_url:
                    profile_url = douyin_author_profile_url(previous, row["profile_url"])
                    if profile_url:
                        stable_key = row["stable_key"]
            monitored_id = row["id"]
            conn.execute(
                """
                UPDATE monitored_users
                SET stable_key = ?, display_name = COALESCE(NULLIF(?, ''), display_name),
                    profile_url = COALESCE(NULLIF(?, ''), profile_url),
                    raw_identity = COALESCE(NULLIF(?, ''), raw_identity),
                    source_audit_result_id = COALESCE(?, source_audit_result_id),
                    source_job_id = COALESCE(NULLIF(?, ''), source_job_id),
                    author_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    stable_key,
                    display_name,
                    profile_url,
                    raw_identity,
                    source_audit_result_id,
                    source_job_id,
                    json.dumps(author or {}, ensure_ascii=False),
                    now,
                    monitored_id,
                ),
            )
            return monitored_id

        monitored_id = uuid4().hex[:12]
        conn.execute(
            """
            INSERT INTO monitored_users (
                id, owner_user_id, platform, stable_key, display_name, profile_url, raw_identity,
                source_audit_result_id, source_job_id, author_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                monitored_id,
                owner_user_id,
                platform,
                stable_key,
                display_name,
                profile_url,
                raw_identity,
                source_audit_result_id,
                source_job_id,
                json.dumps(author or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        return monitored_id

    def _upsert_related_account(
        self,
        conn: sqlite3.Connection,
        *,
        owner_user_id: str,
        monitored_user_id: str,
        platform: str,
        stable_key: str,
        display_name: str,
        profile_url: str,
        raw_identity: str,
        public_douyin_id: str,
        sec_uid: str,
        source_comment_id: str,
        source_comment_text: str,
        source_risk_content: str,
        source_audit_result_id: int | None,
        source_job_id: str,
        analysis_job_id: str,
        analysis_status: str,
        now: str,
    ) -> str:
        if platform == "dy" and sec_uid:
            stable_key = f"sec_uid:{sec_uid}"
        # Legacy client-supplied identity keys do not prove which user wrote a
        # comment. A matching parent result + exact source comment can do so.
        row = conn.execute(
            """
            SELECT id FROM suspected_related_accounts
            WHERE owner_user_id = ? AND monitored_user_id = ? AND platform = ?
              AND (stable_key = ? OR (source_audit_result_id = ? AND source_comment_id = ?))
            ORDER BY (stable_key = ?) DESC, created_at, id LIMIT 1
            """,
            (owner_user_id, monitored_user_id, platform, stable_key,
             source_audit_result_id, source_comment_id, stable_key),
        ).fetchone()
        if row:
            related_id = row["id"]
            conn.execute(
                """
                UPDATE suspected_related_accounts
                SET stable_key = ?, display_name = COALESCE(NULLIF(?, ''), display_name),
                    profile_url = COALESCE(NULLIF(?, ''), profile_url),
                    raw_identity = COALESCE(NULLIF(?, ''), raw_identity),
                    public_douyin_id = COALESCE(NULLIF(?, ''), public_douyin_id),
                    sec_uid = COALESCE(NULLIF(?, ''), sec_uid),
                    source_comment_id = COALESCE(NULLIF(?, ''), source_comment_id),
                    source_comment_text = COALESCE(NULLIF(?, ''), source_comment_text),
                    source_risk_content = COALESCE(NULLIF(?, ''), source_risk_content),
                    source_audit_result_id = COALESCE(?, source_audit_result_id),
                    source_job_id = COALESCE(NULLIF(?, ''), source_job_id),
                    analysis_job_id = COALESCE(NULLIF(?, ''), analysis_job_id),
                    analysis_status = CASE
                        WHEN NULLIF(?, '') IS NOT NULL THEN 'job_created'
                        WHEN NULLIF(analysis_job_id, '') IS NULL THEN ?
                        ELSE analysis_status
                    END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    stable_key,
                    display_name,
                    profile_url,
                    raw_identity,
                    public_douyin_id,
                    sec_uid,
                    source_comment_id,
                    source_comment_text,
                    source_risk_content,
                    source_audit_result_id,
                    source_job_id,
                    analysis_job_id,
                    analysis_job_id,
                    analysis_status,
                    now,
                    related_id,
                ),
            )
            return related_id

        related_id = uuid4().hex[:12]
        conn.execute(
            """
            INSERT INTO suspected_related_accounts (
                id, owner_user_id, monitored_user_id, platform, stable_key, display_name, profile_url,
                raw_identity, public_douyin_id, sec_uid, source_comment_id, source_comment_text, source_risk_content,
                source_audit_result_id, source_job_id, analysis_job_id, analysis_status,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                related_id,
                owner_user_id,
                monitored_user_id,
                platform,
                stable_key,
                display_name,
                profile_url,
                raw_identity,
                public_douyin_id,
                sec_uid,
                source_comment_id,
                source_comment_text,
                source_risk_content,
                source_audit_result_id,
                source_job_id,
                analysis_job_id,
                analysis_status,
                now,
                now,
            ),
        )
        return related_id

    def _row_to_monitored_user(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        related_rows = conn.execute(
            """
            SELECT
                r.*,
                j.status AS job_status,
                j.display_name AS job_display_name,
                j.created_at AS job_created_at,
                j.updated_at AS job_updated_at
            FROM suspected_related_accounts r
            LEFT JOIN jobs j ON j.id = r.analysis_job_id
            WHERE r.monitored_user_id = ?
            ORDER BY r.updated_at DESC, r.created_at DESC
            """,
            (row["id"],),
        ).fetchall()
        author = self._loads_json(row["author_json"], {})
        platform = row["platform"]
        author = author if isinstance(author, dict) else {}
        sec_uid = (douyin_sec_uid(author.get("sec_uid")) if platform == "dy"
                   else account_identity_text(author.get("sec_uid")))
        profile_url = self.author_profile_url(platform, author, row["profile_url"])
        return {
            "id": row["id"],
            "platform": row["platform"],
            "stable_key": row["stable_key"],
            "display_name": row["display_name"] or "",
            "profile_url": profile_url,
            "public_douyin_id": self._public_douyin_id(author, platform),
            "sec_uid": sec_uid,
            "raw_identity": row["raw_identity"] or "",
            "source_audit_result_id": row["source_audit_result_id"],
            "source_job_id": row["source_job_id"] or "",
            "author": author,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "suspected_related_accounts": [
                self._row_to_related_account(related)
                for related in related_rows
            ],
        }

    def _row_to_related_account(self, row: sqlite3.Row) -> dict:
        job_status = row["job_status"] or ""
        analysis_status = job_status or row["analysis_status"] or "job_created"
        sec_uid = account_identity_text(row["sec_uid"])
        profile_url = ""
        if row["platform"] == "dy":
            sec_uid = douyin_sec_uid(sec_uid)
            profile_url = douyin_author_profile_url({"sec_uid": sec_uid}, row["profile_url"])
        return {
            "id": row["id"],
            "monitored_user_id": row["monitored_user_id"],
            "platform": row["platform"],
            "stable_key": row["stable_key"],
            "display_name": row["display_name"] or "",
            "profile_url": profile_url,
            "raw_identity": row["raw_identity"] or "",
            "public_douyin_id": row["public_douyin_id"] or "",
            "sec_uid": sec_uid,
            "source_comment_id": row["source_comment_id"] or "",
            "source_comment_text": row["source_comment_text"] or "",
            "source_risk_content": row["source_risk_content"] or "",
            "source_audit_result_id": row["source_audit_result_id"],
            "source_job_id": row["source_job_id"] or "",
            "analysis_job_id": row["analysis_job_id"] or "",
            "analysis_status": analysis_status,
            "job_created_at": row["job_created_at"] or "",
            "job_updated_at": row["job_updated_at"] or "",
            "analysis_job": {
                "id": row["analysis_job_id"] or "",
                "status": job_status,
                "display_name": row["job_display_name"] or "",
                "created_at": row["job_created_at"] or "",
                "updated_at": row["job_updated_at"] or "",
            },
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _find_source_comment(self, parent_audit_result: dict, comment_id: str) -> dict:
        comments = parent_audit_result.get("comments") or []
        if not isinstance(comments, list):
            return {}
        if comment_id:
            for comment in comments:
                if not isinstance(comment, dict):
                    continue
                current = self._first_text(comment.get("comment_id"), comment.get("id"))
                if current == comment_id:
                    return comment
        return {}

    def _stable_account_key(
        self,
        *,
        platform: str,
        profile_url: str = "",
        raw_identity: str = "",
        display_name: str = "",
    ) -> str:
        normalized_url = self._normalize_profile_url(profile_url)
        if normalized_url:
            return f"url:{normalized_url}"
        identity = self._first_text(raw_identity)
        if identity:
            return f"id:{identity}"
        name = self._first_text(display_name)
        if name:
            return f"name:{name.lower()}"
        return f"platform:{platform or 'unknown'}"

    def _normalize_profile_url(self, value: str) -> str:
        text = self._first_text(value)
        if not text:
            return ""
        try:
            from urllib.parse import urlparse

            parsed = urlparse(text)
        except ValueError:
            return text.rstrip("/").lower()
        if not parsed.scheme or not parsed.netloc:
            return text.rstrip("/").lower()
        path = parsed.path.rstrip("/")
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"

    @staticmethod
    def author_profile_url(platform: str, author: dict, stored_url: str | None = None) -> str:
        if platform == "dy":
            return douyin_author_profile_url(author, stored_url)
        fields = ("profile_url", "homepage_url", "homepage", "user_url", "url")
        return account_identity_text(stored_url, *(author.get(key) for key in fields))

    @classmethod
    def _public_douyin_id(cls, identity: dict, platform: str) -> str:
        if cls._normalize_platform_label(platform) != "dy" or not isinstance(identity, dict):
            return ""
        return account_identity_text(identity.get("user_unique_id"), identity.get("short_user_id"))

    @classmethod
    def _normalize_platform_label(cls, value: str) -> str:
        text = cls._first_text(value).lower()
        return {
            "抖音": "dy",
            "douyin": "dy",
            "小红书": "xhs",
            "xiaohongshu": "xhs",
            "快手": "ks",
            "kuaishou": "ks",
        }.get(text, text)

    @staticmethod
    def _first_text(*values) -> str:
        for value in values:
            text = str(value or "").strip()
            if text:
                return text
        return ""

    def _row_to_job(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        log_limit: int | None = None,
    ) -> dict:
        job = dict(row)
        job["library_ids"] = self._loads_json(job.get("library_ids"), [])
        job["capabilities"] = self._loads_json(job.get("capabilities"), [])
        job["rule_snapshot"] = self._loads_json(job.get("rule_snapshot"), {})
        job["lexicon_keywords"] = self._loads_json(job.get("lexicon_keywords"), [])
        job["prompt_profile_snapshot"] = self._loads_json(job.get("prompt_profile_snapshot"), {})
        job["geographic_plan"] = self._loads_json(job.get("geographic_plan"), None)
        upload_manifest = self._loads_json(job.pop("upload_manifest", None), None)
        if upload_manifest is not None:
            job["upload_manifest"] = upload_manifest
        job["requested_config"] = self._loads_json(job.get("requested_config"), {})
        job["effective_config"] = self._loads_json(job.get("effective_config"), {})
        if job.get("crawl_mode") == "detail":
            job["post_url"] = job["effective_config"].get("post_url")
        for key in ("collect_comments", "collect_media"):
            if key in job["effective_config"]:
                job[key] = bool(job["effective_config"][key])
        job["items"] = self._loads_json(job.get("items"), [])
        job["control"] = self._normalize_control(job.get("control"))
        job["get_sub_comment"] = bool(job.get("get_sub_comment"))
        job["auto_analyze"] = bool(job.get("auto_analyze"))
        job["run_crawler"] = bool(job.get("run_crawler"))
        job["archived"] = bool(job.get("archived"))
        if log_limit is None:
            logs = conn.execute(
                """SELECT time, stage, level, message, reason, error_code, retryable, action
                   FROM job_logs WHERE job_id = ? ORDER BY id ASC""",
                (job["id"],),
            ).fetchall()
        elif log_limit > 0:
            logs = conn.execute(
                """
                SELECT time, stage, level, message, reason, error_code, retryable, action
                FROM (
                    SELECT id, time, stage, level, message, reason, error_code, retryable, action
                    FROM job_logs
                    WHERE job_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (job["id"], log_limit),
            ).fetchall()
        else:
            logs = []
        job["logs"] = [
            {
                "time": log["time"],
                "stage": log["stage"],
                "level": log["level"],
                "message": log["message"],
                "reason": log["reason"],
                "error_code": log["error_code"],
                "retryable": None if log["retryable"] is None else bool(log["retryable"]),
                "action": log["action"],
            }
            for log in logs
        ]
        return job

    @staticmethod
    def _classify_log(message: str) -> tuple[str, str]:
        text = str(message or "")
        # Zero counters such as "失败=0" or "漏项=0" describe a successful
        # summary and must not promote the event merely because the label is
        # also used by real warning/error messages.
        semantic_text = re.sub(
            r"(?:失败|异常|超时|不可用|漏项)\s*[=:：]\s*0(?!\d)",
            "",
            text,
        )
        if any(token in semantic_text for token in (
            "任务失败",
            "审核线程异常",
            "继续分析失败",
            "本地视频审核任务失败",
            "审核失败（",
            "重试后仍漏项",
            "连续两次超时",
        )):
            level = "error"
        elif any(token in semantic_text for token in (
            "失败",
            "异常",
            "不可用",
            "超时",
            "重试",
            "暂停",
            "停止",
            "跳过",
            "冷却",
            "降级",
            "兜底",
            "漏项",
            "回退",
        )):
            level = "warning"
        else:
            level = "info"
        if any(token in text for token in ("参数", "limit", "配置")):
            stage = "configuration"
        elif any(token in text for token in ("账号", "登录", "验证")):
            stage = "account"
        elif any(token in text for token in ("控制指令", "暂停", "恢复", "停止")):
            stage = "control"
        elif any(token in text for token in ("评论", "媒体", "图片", "视频", "OCR", "ASR", "音频")):
            stage = "media"
        elif any(token in text for token in ("ingestion", "入库", "batch")):
            stage = "ingestion"
        elif any(token in text for token in ("爬取", "采集", "MediaCrawler", "分页")):
            stage = "crawl"
        elif any(token in text for token in ("分析", "审核", "研判", "队列")):
            stage = "analysis"
        elif any(token in text for token in ("恢复", "中断")):
            stage = "recovery"
        else:
            stage = "pipeline"
        return stage, level

    @staticmethod
    def _warning_metadata(message: str) -> tuple[str, str, bool, str]:
        """Provide safe, stable diagnostics for inferred WARN events.

        Call sites can still supply more precise fields; ``log`` only uses these
        values for fields the caller omitted.  Reasons intentionally avoid raw
        exception text because logs are also projected into the public API.
        """
        text = str(message or "")
        rules: tuple[tuple[tuple[str, ...], tuple[str, str, bool, str]], ...] = (
            (
                ("ASR 翻译返回不完整",),
                (
                    "ASR 翻译输出不完整，已自动拆分重试",
                    "asr_translation_incomplete",
                    True,
                    "retry_in_smaller_batches",
                ),
            ),
            (
                ("ASR 翻译未完成",),
                (
                    "ASR 翻译未生成可用结果，已保留原始转写并继续",
                    "asr_translation_failed",
                    True,
                    "continue_with_original_transcript",
                ),
            ),
            (
                ("视频下载失败",),
                (
                    "远程视频下载失败，已跳过该视频并继续审核",
                    "video_download_failed",
                    True,
                    "continue_without_video",
                ),
            ),
            (
                ("图片下载失败",),
                (
                    "远程图片下载失败，已跳过该图片并继续审核",
                    "image_download_failed",
                    True,
                    "continue_without_image",
                ),
            ),
            (
                ("远程媒体不是可播放视频",),
                (
                    "远程媒体不是可播放的视频文件，已安全跳过",
                    "invalid_remote_video",
                    False,
                    "skip_invalid_video",
                ),
            ),
            (
                ("媒体已确定无音轨",),
                (
                    "媒体没有音轨，无需执行语音识别",
                    "audio_track_missing",
                    False,
                    "skip_asr",
                ),
            ),
            (
                ("音频抽取失败",),
                (
                    "未能抽取音频，已跳过语音识别并继续视频审核",
                    "audio_extraction_failed",
                    True,
                    "continue_without_asr",
                ),
            ),
            (
                ("音频/转写失败",),
                (
                    "音频处理或语音识别未完成，已继续处理其他证据",
                    "audio_transcription_failed",
                    True,
                    "continue_without_asr",
                ),
            ),
            (
                ("ASR 未识别到有效语音文本",),
                (
                    "语音识别未产生有效文本，无需执行翻译",
                    "asr_text_empty",
                    False,
                    "skip_asr_translation",
                ),
            ),
            (
                ("融合模型调用", "超时", "将重试"),
                (
                    "融合审核调用超时，正在执行预期重试",
                    "fusion_timeout_retry",
                    True,
                    "retry_fusion",
                ),
            ),
            (
                ("评论审核", "漏项"),
                (
                    "评论审核结果不完整，正在执行补偿处理",
                    "comment_audit_incomplete",
                    True,
                    "retry_missing_comments",
                ),
            ),
            (
                ("账号", "冷却"),
                (
                    "采集账号处于冷却期，当前任务将等待或切换账号",
                    "crawler_account_cooldown",
                    True,
                    "wait_or_switch_account",
                ),
            ),
            (
                ("限流",),
                (
                    "平台请求受到限流，需等待冷却后继续",
                    "crawler_rate_limited",
                    True,
                    "wait_and_retry",
                ),
            ),
        )
        for required_tokens, metadata in rules:
            if all(token in text for token in required_tokens):
                return metadata

        if "暂停" in text:
            return (
                "任务已在安全检查点暂停",
                "operation_paused",
                True,
                "resume_when_ready",
            )
        if "停止" in text:
            return (
                "任务或当前处理阶段已安全停止",
                "operation_stopped",
                True,
                "resume_or_restart",
            )
        if any(token in text for token in ("降级", "兜底", "回退")):
            return (
                "已启用预期的降级或兜底路径继续处理",
                "expected_fallback",
                False,
                "continue_with_fallback",
            )
        if "跳过" in text:
            return (
                "当前步骤不满足处理条件，已跳过并继续",
                "expected_skip",
                False,
                "skip_and_continue",
            )
        if any(token in text for token in ("重试", "超时", "漏项")):
            return (
                "当前步骤未完整完成，系统将按既定策略重试",
                "expected_retry",
                True,
                "retry",
            )
        if any(token in text for token in ("失败", "异常", "不可用")):
            return (
                "当前步骤未完成，任务已继续或等待后续恢复",
                "recoverable_operation_failure",
                True,
                "continue_or_retry",
            )
        return (
            "任务进入需要关注但不阻断执行的状态",
            "operation_degraded",
            False,
            "inspect_if_repeated",
        )

    def _to_db_value(self, key: str, value):
        if key in JSON_FIELDS:
            if key == "control":
                return json.dumps(self._normalize_control(value), ensure_ascii=False)
            if key in JSON_OBJECT_FIELDS:
                return json.dumps(value or {}, ensure_ascii=False)
            return json.dumps(value or [], ensure_ascii=False)
        if key in {"get_sub_comment", "auto_analyze", "run_crawler"}:
            return 1 if value else 0
        return value

    def _loads_json(self, value, fallback):
        if not value:
            return fallback
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return fallback

    def _normalize_control(self, value) -> dict:
        loaded = value if isinstance(value, dict) else self._loads_json(value, {})
        control = dict(DEFAULT_CONTROL)
        if isinstance(loaded, dict):
            control.update(loaded)
        return control


job_store = JobStore()
