from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from time import monotonic
from typing import Callable, Iterable

from backend.investigation_creation.execution_health import run_sql_transaction

from . import monitored_risk
from .config import settings
from .creator_url import account_identity_text, douyin_author_profile_url


def _validated_collection_source(value: dict) -> dict:
    from .crawler_route import CollectionRouteError, route_contract
    try:
        return route_contract().validate_collection_route_provenance(value)
    except Exception as exc:
        if getattr(exc, "code", None):
            raise CollectionRouteError(exc.code) from None
        raise


def utc_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def content_identity(item: dict, platform: str) -> str:
    fields = {
        "xhs": ("note_id", "note_url"),
        "dy": ("aweme_id", "note_id", "aweme_url"),
        "ks": ("video_id", "note_id", "video_url"),
    }.get(platform, ("note_id", "url"))
    for field in fields:
        value = item.get(field)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            if value > 0:
                return str(value)
            continue
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if cleaned != value or cleaned.lower() in {"", "none", "null", "undefined"}:
            continue
        return cleaned
    return ""


SELECTED_CONTENT_PAYLOAD_UNAVAILABLE = "selected_content_payload_unavailable"


class SelectedContentPayloadUnavailableError(RuntimeError):
    code = SELECTED_CONTENT_PAYLOAD_UNAVAILABLE

    def __init__(self, task_content_id: int, reason: str):
        self.task_content_id = task_content_id
        self.reason = reason
        super().__init__(f"{self.code}: task_content_id={task_content_id}: {reason}")


def comment_content_identity(comment: dict, platform: str) -> str:
    fields = {
        "xhs": ("note_id",),
        "dy": ("aweme_id", "note_id"),
        "ks": ("video_id", "note_id"),
    }.get(platform, ("note_id",))
    for field in fields:
        value = comment.get(field)
        if value:
            return str(value)
    return ""


def safe_part(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in value)
    return cleaned[:120] or "unknown"


class AuditResultStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or (settings.data_dir / "audit_index.sqlite3")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        from backend.investigation_creation.execution_health import FencedConnection
        conn = sqlite3.connect(self.db_path, factory=FencedConnection)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS audit_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    content_id INTEGER,
                    platform TEXT NOT NULL,
                    content_key TEXT NOT NULL,
                    note_id TEXT,
                    url TEXT,
                    title TEXT,
                    author_key TEXT,
                    author_json TEXT,
                    decision TEXT,
                    risk_level TEXT,
                    categories_json TEXT,
                    summary TEXT,
                    evidence_count INTEGER NOT NULL DEFAULT 0,
                    risk_image_count INTEGER NOT NULL DEFAULT 0,
                    risk_frame_count INTEGER NOT NULL DEFAULT 0,
                    comment_count INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT NOT NULL,
                    result_path TEXT,
                    model_text TEXT,
                    model_vl TEXT,
                    prompt_version TEXT,
                    audit_config_revision_id TEXT,
                    review_status TEXT,
                    review_note TEXT,
                    reviewed_at TEXT,
                    analyzed_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(job_id, content_key)
                );

                CREATE INDEX IF NOT EXISTS idx_audit_results_job_seq
                ON audit_results(job_id, id);

                CREATE INDEX IF NOT EXISTS idx_audit_results_job_decision
                ON audit_results(job_id, decision, risk_level);

                CREATE INDEX IF NOT EXISTS idx_audit_results_author
                ON audit_results(job_id, author_key);

                """
            )
            monitored_risk.create_indexes(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit_results)").fetchall()}
            if "audit_config_revision_id" not in columns:
                conn.execute("ALTER TABLE audit_results ADD COLUMN audit_config_revision_id TEXT")
            if "review_status" not in columns:
                conn.execute("ALTER TABLE audit_results ADD COLUMN review_status TEXT")
            if "review_note" not in columns:
                conn.execute("ALTER TABLE audit_results ADD COLUMN review_note TEXT")
            if "reviewed_at" not in columns:
                conn.execute("ALTER TABLE audit_results ADD COLUMN reviewed_at TEXT")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_results_revision
                ON audit_results(audit_config_revision_id)
                """
            )

    def upsert_result(
        self,
        *,
        job_id: str,
        platform: str,
        content_key: str,
        result: dict,
        result_path: str = "",
        content_id: int | None = None,
        model_text: str | None = None,
        model_vl: str | None = None,
        prompt_version: str = "",
        audit_config_revision_id: str = "",
    ) -> dict:
        now = utc_now()
        author = result.get("author") if isinstance(result.get("author"), dict) else {}
        categories = result.get("categories") or []
        if not isinstance(categories, list):
            categories = [str(categories)]

        note_id = str(result.get("note_id") or content_key or "")
        stable_content_key = str(content_key or note_id or result.get("url") or "unknown")
        payload = {
            "job_id": job_id,
            "content_id": content_id,
            "platform": platform,
            "content_key": stable_content_key,
            "note_id": note_id,
            "url": str(result.get("url") or ""),
            "title": str(result.get("title") or result.get("desc") or ""),
            "author_key": self._author_key(author),
            "author_json": json.dumps(author, ensure_ascii=False),
            "decision": str(result.get("decision") or "review"),
            "risk_level": str(result.get("risk_level") or "unknown"),
            "categories_json": json.dumps(categories, ensure_ascii=False),
            "summary": str(result.get("summary") or ""),
            "evidence_count": self._evidence_count(result),
            "risk_image_count": len(result.get("risk_images") or []),
            "risk_frame_count": len(result.get("risk_frames") or []),
            "comment_count": int(result.get("comments_count") or len(result.get("comments") or [])),
            "result_json": json.dumps(result, ensure_ascii=False),
            "result_path": result_path,
            "model_text": model_text if model_text is not None else settings.qwen_text_model,
            "model_vl": model_vl if model_vl is not None else settings.qwen_vl_model,
            "prompt_version": prompt_version,
            "audit_config_revision_id": audit_config_revision_id,
            "analyzed_at": now,
            "created_at": now,
            "updated_at": now,
        }

        columns = list(payload.keys())
        placeholders = ", ".join("?" for _ in columns)
        update_columns = [column for column in columns if column not in {"id", "job_id", "content_key", "created_at"}]
        assignments = ", ".join(f"{column} = excluded.{column}" for column in update_columns)
        values = [payload[column] for column in columns]

        def write(conn):
            # Serialize the archive check with this write so deletion cannot race a late result.
            if self._job_is_archived(conn, job_id):
                return {}
            conn.execute(
                f"""
                INSERT INTO audit_results ({", ".join(columns)})
                VALUES ({placeholders})
                ON CONFLICT(job_id, content_key) DO UPDATE SET {assignments}
                """,
                values,
            )
            row = conn.execute(
                "SELECT * FROM audit_results WHERE job_id = ? AND content_key = ?",
                (job_id, stable_content_key),
            ).fetchone()
            return row

        row = run_sql_transaction(self._connect, write, lock=self._lock,
                                  reason="audit_result_database")
        return self._row_to_item(row) if row else {}

    def list_results(
        self,
        job_id: str = "",
        *,
        after_id: int = 0,
        offset: int = 0,
        limit: int = 500,
        decision: str = "",
        risk_level: str = "",
        result_category: str = "",
        author_key: str = "",
        keyword: str = "",
        sort: str = "id",
        compact: bool = False,
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> dict:
        limit = min(max(int(limit or 500), 1), 1000)
        offset = max(int(offset or 0), 0)
        where = []
        params: list[object] = []
        if job_id:
            where.append("job_id = ?")
            params.append(job_id)

        if after_id > 0:
            where.append("id > ?")
            params.append(after_id)
        if decision:
            where.append("decision = ?")
            params.append(decision)
        if risk_level:
            where.append("risk_level = ?")
            params.append(risk_level)
        if result_category:
            from .risk_summary import result_category_sql
            if result_category not in {"high", "medium", "review", "safe"}:
                raise ValueError("Invalid result category")
            where.append(f"({result_category_sql()}) = ?")
            params.append(result_category)
        if author_key:
            where.append("author_key = ?")
            params.append(author_key)
        if keyword:
            like = f"%{keyword}%"
            where.append(
                "(title LIKE ? OR summary LIKE ? OR note_id LIKE ? OR url LIKE ? OR result_json LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        order_sql = self._order_sql(sort)
        with self._lock, self._connect() as conn:
            visible, scope_params = self._visible_results_filter(conn, owner_user_id, granted_job_ids)
            where.append(visible)
            params.extend(scope_params)
            where_sql = " AND ".join(where) if where else "1 = 1"
            total_row = conn.execute(
                f"SELECT COUNT(*) AS count FROM audit_results WHERE {where_sql}",
                params,
            ).fetchone()
            rows = conn.execute(
                f"SELECT * FROM audit_results WHERE {where_sql} {order_sql} LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()

        items = [self._row_to_item(row) for row in rows]
        if compact:
            items = [self._compact_list_item(item) for item in items]
        next_after_id = max((int(item.get("id") or 0) for item in items), default=after_id)
        return {
            "items": items,
            "next_after_id": next_after_id,
            "total": int(total_row["count"] or 0) if total_row else 0,
        }

    def list_monitored_risk_outputs(
        self,
        account: dict,
        *,
        owner_user_id: str | None,
        granted_job_ids: tuple[str, ...] = (),
        offset: int = 0,
        limit: int = 20,
        as_of: datetime | None = None,
    ) -> dict:
        with self._connect() as conn:
            visible, scope = self._visible_results_filter(conn, owner_user_id, granted_job_ids)
            as_of, rows = monitored_risk.select_outputs(
                conn, account, visible, scope, offset=max(0, offset),
                limit=min(max(1, limit), 1000), as_of=as_of,
            )

        counts = ("total", "recent_count", "high_risk_count", "medium_risk_count", "pending_review_count")
        items = []
        latest = None
        for row in rows:
            if row["id"] is None:
                continue
            item = self._row_to_item(row)
            item.update(updated_at=row["updated_at"], created_at=row["created_at"])
            compact = self._compact_list_item(item)
            if row["is_latest"]:
                latest = compact
            if row["page_id"] is not None:
                items.append(compact)
        return {**{key: rows[0][key] for key in counts}, "as_of": as_of.isoformat(),
                "items": items, "latest_risk": latest}

    def _visible_results_filter(self, conn, owner_user_id, granted_job_ids):
        if not self._has_jobs_table(conn):
            return ("1 = 1" if owner_user_id is None else "0 = 1"), []
        if owner_user_id is None:
            return (
                "NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.id = audit_results.job_id AND jobs.archived = 1)",
                [],
            )
        grants = tuple(str(item) for item in granted_job_ids if item)
        scope = "jobs.owner_user_id = ?"
        if grants:
            placeholders = ",".join("?" for _ in grants)
            scope += f" OR jobs.id IN ({placeholders})"
        return (
            "EXISTS (SELECT 1 FROM jobs WHERE jobs.id = audit_results.job_id "
            f"AND jobs.archived IS NOT 1 AND ({scope}))",
            [owner_user_id, *grants],
        )

    def risk_summaries_for_jobs(
        self, job_ids: Iterable[str]
    ) -> dict[str, dict[str, object]]:
        """Build full-result workspace summaries in bounded batch queries."""
        from .risk_summary import effective_result_value_sql, summarize_audit_results

        normalized = tuple(
            dict.fromkeys(
                str(job_id).strip()
                for job_id in job_ids
                if str(job_id).strip()
            )
        )
        summaries = {job_id: summarize_audit_results(()) for job_id in normalized}
        with self._lock, self._connect() as conn:
            for start in range(0, len(normalized), 500):
                batch = normalized[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    WITH inputs AS (
                        SELECT job_id, decision, risk_level,
                               CASE WHEN json_valid(result_json) THEN result_json END AS payload
                        FROM audit_results WHERE job_id IN ({placeholders})
                    )
                    SELECT job_id,
                           {effective_result_value_sql('risk_level')} AS risk_level,
                           {effective_result_value_sql('decision')} AS decision,
                           json_extract(payload, '$.audit_completion_status') AS audit_completion_status,
                           json_type(payload, '$.manual_review_required') AS review_type
                    FROM inputs ORDER BY job_id
                    """,
                    batch,
                )
                for job_id, group in groupby(rows, itemgetter("job_id")):
                    summaries[job_id] = summarize_audit_results(
                        {
                            "decision": row["decision"],
                            "risk_level": row["risk_level"],
                            "audit_completion_status": row["audit_completion_status"],
                            "manual_review_required": row["review_type"] == "true",
                        }
                        for row in group
                    )
        return summaries

    def list_comment_risk_users(
        self,
        *,
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> list[dict]:
        """Aggregate authorized risky comments by their own source identity."""
        profiles: dict[str, dict] = {}
        window_end = datetime.now(timezone.utc).timestamp()
        window_start = window_end - (30 * 24 * 60 * 60)
        after_id = 0
        while True:
            with self._lock, self._connect() as conn:
                visible, params = self._visible_results_filter(conn, owner_user_id, granted_job_ids)
                rows = conn.execute(
                    f"SELECT * FROM audit_results WHERE id > ? AND {visible} ORDER BY id LIMIT 16",
                    [after_id, *params],
                ).fetchall()
            if not rows:
                break
            for row in rows:
                self._collect_comment_risk_profiles(
                    profiles,
                    self._row_to_item(row),
                    window_start=window_start,
                    window_end=window_end,
                )
            after_id = rows[-1]["id"]

        output = []
        for profile in profiles.values():
            comments = sorted(
                profile.pop("_comments_by_key").values(),
                key=lambda item: item["occurred_at"],
                reverse=True,
            )
            high = sum(item["risk_level"] == "high" for item in comments)
            medium = sum(item["risk_level"] == "medium" for item in comments)
            review = sum(item["risk_level"] == "review" for item in comments)
            if not (high >= 1 or medium + review >= 2):
                continue
            profile.update(
                violation_count=len(comments),
                high_risk_count=high,
                medium_risk_count=medium,
                pending_review_count=review,
                comment_area_count=len(
                    {item["source_audit_result_id"] for item in comments}
                ),
                latest_at=comments[0]["occurred_at"] if comments else "",
                comments=comments,
            )
            output.append(profile)
        return sorted(
            output,
            key=lambda item: (
                -int(item["high_risk_count"]),
                -int(item["medium_risk_count"]),
                -int(item["pending_review_count"]),
                str(item["latest_at"]),
            ),
        )

    @classmethod
    def _collect_comment_risk_profiles(
        cls,
        profiles: dict[str, dict],
        result: dict,
        *,
        window_start: float,
        window_end: float,
    ) -> None:
        comments = result.get("comments") or []
        if not isinstance(comments, list):
            return
        platform = cls._comment_platform(result.get("platform"))
        result_id = int(result.get("audit_result_id") or result.get("id") or 0)
        job_id = str(result.get("job_id") or "")
        analyzed_at = str(result.get("analyzed_at") or result.get("updated_at") or "")
        source_title = str(
            result.get("content_title")
            or result.get("title_zh")
            or result.get("title")
            or result.get("note_id")
            or "来源内容"
        )
        for raw in comments:
            if not isinstance(raw, dict):
                continue
            risk_level = cls._comment_risk_level(raw)
            if not risk_level:
                continue
            comment_id = str(raw.get("comment_id") or raw.get("id") or "").strip()
            if not comment_id:
                continue
            occurred_at = cls._comment_occurred_at(raw, analyzed_at)
            occurred_timestamp = cls._iso_timestamp(occurred_at)
            # Unknown timestamps cannot be proven to belong to the recent window.
            if not (window_start <= occurred_timestamp <= window_end):
                continue
            profile_url = douyin_author_profile_url(raw) if platform == "dy" else ""
            sec_uid = (profile_url.rsplit("/", 1)[-1] if platform == "dy"
                       else account_identity_text(raw.get("sec_uid")))
            public_id = cls._comment_public_douyin_id(raw, platform)
            internal_user_id = account_identity_text(raw.get("user_id"))
            if sec_uid:
                stable_key = f"{platform}:sec_uid:{sec_uid}"
            elif public_id:
                stable_key = f"{platform}:public_id:{public_id}"
            elif internal_user_id:
                stable_key = f"{platform}:internal_id:{internal_user_id}"
            else:
                stable_key = f"{platform}:source:{result_id}:{comment_id}"
            profile = profiles.setdefault(
                stable_key,
                {
                    "id": stable_key,
                    "platform": platform,
                    "display_name": str(
                        raw.get("nickname") or public_id or internal_user_id or "评论用户"
                    ),
                    "public_douyin_id": public_id,
                    "sec_uid": sec_uid,
                    "profile_url": profile_url,
                    "avatar_url": str(raw.get("avatar") or raw.get("avatar_url") or ""),
                    "_comments_by_key": {},
                },
            )
            comment = {
                "source_comment_id": comment_id,
                "content": str(raw.get("content") or raw.get("text") or ""),
                "risk_level": risk_level,
                "risk_score": cls._comment_risk_score(raw, risk_level),
                "source_audit_result_id": result_id,
                "source_job_id": job_id,
                "source_title": source_title,
                "occurred_at": occurred_at,
            }
            library = raw.get("primary_library")
            if isinstance(library, dict):
                comment["primary_library"] = {
                    "id": str(library.get("id") or ""),
                    "label": str(library.get("label") or library.get("name") or ""),
                }
            dedupe_key = f"{platform}:{comment_id}"
            previous = profile["_comments_by_key"].get(dedupe_key)
            if previous is None or occurred_at > previous["occurred_at"]:
                profile["_comments_by_key"][dedupe_key] = comment

    @staticmethod
    def _comment_platform(value: object) -> str:
        normalized = str(value or "").strip().lower()
        return {"抖音": "dy", "douyin": "dy", "小红书": "xhs", "xiaohongshu": "xhs"}.get(
            normalized, normalized or "unknown"
        )

    @staticmethod
    def _comment_public_douyin_id(comment: dict, platform: str) -> str:
        if platform != "dy":
            return ""
        return account_identity_text(comment.get("user_unique_id"), comment.get("short_user_id"))

    @staticmethod
    def _comment_risk_level(comment: dict) -> str:
        if comment.get('media_contract_version'):
            from backend.domain.comment_audit import confirmed_comment_findings
            levels = [f['risk_level'] for f in confirmed_comment_findings(comment)]
            return 'high' if 'high' in levels else 'medium' if 'medium' in levels else 'review' if levels else ''
        if comment.get('audit_status') in {'failed', 'pending', 'queued'}:
            return ''
        value = str(
            comment.get("risk_level")
            or comment.get("evidence_risk_level")
            or ""
        ).strip().lower()
        if value in {"high", "高", "高危"}:
            return "high"
        if value in {"medium", "mid", "中", "中危"}:
            return "medium"
        if value in {"low", "review", "pending", "待复核"}:
            return "review"
        return ""

    @staticmethod
    def _comment_risk_score(comment: dict, risk_level: str) -> int:
        raw = comment.get("risk_score")
        try:
            return max(0, min(100, int(float(raw))))
        except (TypeError, ValueError):
            return {"high": 90, "medium": 65, "review": 45}[risk_level]

    @staticmethod
    def _comment_occurred_at(comment: dict, fallback: str) -> str:
        raw = comment.get("create_time") or comment.get("created_at")
        try:
            if raw not in (None, ""):
                value = float(raw)
                if value > 10_000_000_000:
                    value /= 1000
                return datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            pass
        text = str(raw or "").strip()
        return text if AuditResultStore._iso_timestamp(text) > 0 else fallback

    @staticmethod
    def _iso_timestamp(value: object) -> float:
        text = str(value or "").strip()
        if not text:
            return 0.0
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        # Existing audit rows use local naive timestamps; datetime.timestamp()
        # applies the process timezone and preserves that established meaning.
        return parsed.timestamp()

    def get_result(
        self,
        result_id: int,
        *,
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> dict | None:
        with self._lock, self._connect() as conn:
            archived_filter = ""
            parameters: list[object] = [result_id]
            if self._has_jobs_table(conn):
                archived_filter = (
                    " AND NOT EXISTS ("
                    "SELECT 1 FROM jobs "
                    "WHERE jobs.id = audit_results.job_id AND jobs.archived = 1"
                    ")"
                )
                if owner_user_id is not None:
                    granted = tuple(
                        str(item) for item in granted_job_ids if str(item)
                    )
                    if granted:
                        placeholders = ",".join("?" for _ in granted)
                        archived_filter += (
                            " AND EXISTS (SELECT 1 FROM jobs "
                            "WHERE jobs.id = audit_results.job_id "
                            f"AND (jobs.owner_user_id = ? OR jobs.id IN ({placeholders})))"
                        )
                        parameters.extend((owner_user_id, *granted))
                    else:
                        archived_filter += (
                            " AND EXISTS (SELECT 1 FROM jobs "
                            "WHERE jobs.id = audit_results.job_id "
                            "AND jobs.owner_user_id = ?)"
                        )
                        parameters.append(owner_user_id)
            elif owner_user_id is not None:
                archived_filter += " AND 0 = 1"
            row = conn.execute(
                f"SELECT * FROM audit_results WHERE id = ?{archived_filter}",
                parameters,
            ).fetchone()
            return self._row_to_item(row) if row else None

    def delete_for_job(self, job_id: str) -> int:
        with self._lock, self._connect() as conn:
            cursor = conn.execute("DELETE FROM audit_results WHERE job_id = ?", (job_id,))
            return int(cursor.rowcount or 0)

    def delete_for_archived_jobs(self) -> int:
        with self._lock, self._connect() as conn:
            if not self._has_jobs_table(conn):
                return 0
            cursor = conn.execute(
                """
                DELETE FROM audit_results
                WHERE job_id IN (SELECT id FROM jobs WHERE archived = 1)
                """
            )
            return int(cursor.rowcount or 0)

    def review_result(
        self,
        result_id: int,
        *,
        status: str,
        note: str = "",
        reviewer: str = "",
        owner_user_id: str | None = None,
        granted_job_ids: tuple[str, ...] = (),
    ) -> dict:
        now = utc_now()
        with self._lock, self._connect() as conn:
            archived_filter = ""
            parameters: list[object] = [result_id]
            if self._has_jobs_table(conn):
                archived_filter = (
                    " AND NOT EXISTS ("
                    "SELECT 1 FROM jobs "
                    "WHERE jobs.id = audit_results.job_id AND jobs.archived = 1"
                    ")"
                )
                if owner_user_id is not None:
                    granted = tuple(
                        str(item) for item in granted_job_ids if str(item)
                    )
                    if granted:
                        placeholders = ",".join("?" for _ in granted)
                        archived_filter += (
                            " AND EXISTS (SELECT 1 FROM jobs "
                            "WHERE jobs.id = audit_results.job_id "
                            f"AND (jobs.owner_user_id = ? OR jobs.id IN ({placeholders})))"
                        )
                        parameters.extend((owner_user_id, *granted))
                    else:
                        archived_filter += (
                            " AND EXISTS (SELECT 1 FROM jobs "
                            "WHERE jobs.id = audit_results.job_id "
                            "AND jobs.owner_user_id = ?)"
                        )
                        parameters.append(owner_user_id)
            elif owner_user_id is not None:
                archived_filter += " AND 0 = 1"
            row = conn.execute(
                f"SELECT * FROM audit_results WHERE id = ?{archived_filter}",
                parameters,
            ).fetchone()
            if not row:
                raise KeyError(result_id)
            result = self._loads_json(row["result_json"], {})
            if not isinstance(result, dict):
                result = {}
            result["review"] = {
                "status": status,
                "note": note,
                "reviewer": reviewer,
                "reviewed_at": now,
            }
            conn.execute(
                """
                UPDATE audit_results
                SET result_json = ?, review_status = ?, review_note = ?, reviewed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(result, ensure_ascii=False), status, note, now, now, result_id),
            )
            row = conn.execute("SELECT * FROM audit_results WHERE id = ?", (result_id,)).fetchone()
            return self._row_to_item(row)

    def representative_author_for_job(self, job_id: str) -> dict:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT author_json
                FROM audit_results
                WHERE job_id = ?
                  AND COALESCE(author_json, '') != ''
                ORDER BY id DESC
                LIMIT 20
                """,
                (job_id,),
            ).fetchall()

        for row in rows:
            author = self._loads_json(row["author_json"], {})
            if not isinstance(author, dict):
                continue
            if any(author.get(key) for key in ("nickname", "user_unique_id", "short_user_id", "user_id", "sec_uid")):
                return author
        return {}

    def _order_sql(self, sort: str) -> str:
        if sort == "risk":
            return """
                ORDER BY
                    CASE decision
                        WHEN 'reject' THEN 3
                        WHEN 'review' THEN 2
                        WHEN 'pass' THEN 1
                        ELSE 0
                    END DESC,
                    CASE risk_level
                        WHEN 'high' THEN 3
                        WHEN 'medium' THEN 2
                        WHEN 'low' THEN 1
                        ELSE 0
                    END DESC,
                    evidence_count DESC,
                    id DESC
            """
        if sort == "latest":
            return "ORDER BY id DESC"
        return "ORDER BY id ASC"

    def _row_to_item(self, row: sqlite3.Row) -> dict:
        result = self._loads_json(row["result_json"], {})
        if not isinstance(result, dict):
            result = {}
        categories = self._loads_json(row["categories_json"], [])
        item = dict(result)
        item.update({
            "id": int(row["id"]),
            "audit_result_id": int(row["id"]),
            "job_id": row["job_id"],
            "content_id": row["content_id"],
            "platform": row["platform"],
            "content_key": row["content_key"],
            "author_key": row["author_key"],
            "result_path": row["result_path"],
            "analyzed_at": row["analyzed_at"],
            "evidence_count": int(row["evidence_count"] or 0),
            "risk_image_count": int(row["risk_image_count"] or 0),
            "risk_frame_count": int(row["risk_frame_count"] or 0),
            "comment_count": int(row["comment_count"] or 0),
            "prompt_version": row["prompt_version"] or result.get("prompt_version") or "",
            "audit_config_revision_id": row["audit_config_revision_id"] or result.get("audit_config_revision_id") or "",
            "review_status": row["review_status"] or "",
            "review_note": row["review_note"] or "",
            "reviewed_at": row["reviewed_at"] or "",
        })
        item.setdefault("note_id", row["note_id"])
        item.setdefault("url", row["url"])
        item.setdefault("title", row["title"])
        item.setdefault("decision", row["decision"] or "review")
        item.setdefault("risk_level", row["risk_level"] or "unknown")
        item.setdefault("categories", categories if isinstance(categories, list) else [])
        item.setdefault("summary", row["summary"] or "")
        return item

    def _compact_list_item(self, item: dict) -> dict:
        fields = (
            "id",
            "audit_result_id",
            "job_id",
            "content_id",
            "platform",
            "content_key",
            "note_id",
            "url",
            "title",
            "title_zh",
            "content_title",
            "desc",
            "desc_zh",
            "summary",
            "decision",
            "risk_level",
            "risk_score",
            "audit_completion_status",
            "audit_gaps",
            "manual_review_required",
            "primary_risk",
            "categories",
            "author_key",
            "author",
            "analyzed_at",
            "updated_at",
            "created_at",
            "review_status",
            "review_note",
            "reviewed_at",
            "audit_config_revision_id",
        )
        compact = {field: item.get(field) for field in fields if item.get(field) is not None}
        compact["evidence_count"] = int(item.get("evidence_count") or 0)
        groups = [value for value in item.get("evidence_groups") or [] if isinstance(value, dict)]
        if groups:
            compact["evidence_groups"] = [
                {key: group.get(key) for key in ("id", "type", "count") if group.get(key) is not None}
                for group in groups
            ]
        evidence = next(
            (
                value
                for value in item.get("evidence_items") or []
                if isinstance(value, dict) and (value.get("risk_library_id") or value.get("risk_library_label"))
            ),
            None,
        )
        if evidence:
            compact["evidence_items"] = [{
                "risk_library_id": evidence.get("risk_library_id"),
                "risk_library_label": evidence.get("risk_library_label"),
            }]
        thumbnail = self._compact_thumbnail_asset(item)
        if thumbnail:
            compact["thumbnail_asset"] = thumbnail
        duration = self._compact_duration(item)
        if duration is not None:
            compact["duration_seconds"] = duration
        return compact

    def _compact_thumbnail_asset(self, item: dict) -> dict:
        index = item.get("evidence_index") if isinstance(item.get("evidence_index"), dict) else {}
        candidates = []
        candidates.extend(item.get("image_analyses") or [])
        candidates.extend(index.get("image_units") or [])
        for field in ("cover_url", "video_cover_url", "thumbnail_url"):
            if item.get(field):
                candidates.append({"url": item[field]})
        for video in item.get("video_results") or []:
            if not isinstance(video, dict):
                continue
            for field in ("timeline_frames", "review_sheets", "segment_reviews"):
                candidates.extend(video.get(field) or [])
        for field in ("timeline_frames", "review_sheets", "segment_reviews"):
            candidates.extend(index.get(field) or [])
        for video in index.get("video_units") or []:
            if isinstance(video, dict):
                candidates.extend(video.get("segment_reviews") or [])

        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            asset = {
                key: candidate.get(key)
                for key in ("asset_rel", "local_path", "original_path", "path", "url")
                if candidate.get(key)
            }
            if asset:
                return asset
        return {}

    def _compact_duration(self, item: dict) -> float | None:
        index = item.get("evidence_index") if isinstance(item.get("evidence_index"), dict) else {}
        values = [
            *((video or {}).get("duration") for video in item.get("video_results") or [] if isinstance(video, dict)),
            *((video or {}).get("duration") for video in index.get("video_units") or [] if isinstance(video, dict)),
        ]
        for value in values:
            try:
                duration = float(value)
            except (TypeError, ValueError):
                continue
            if duration > 0:
                return duration
        return None

    def _author_key(self, author: dict) -> str:
        for key in ("sec_uid", "user_id", "user_unique_id", "nickname"):
            value = author.get(key)
            if value:
                return str(value)
        return "unknown"

    def _evidence_count(self, result: dict) -> int:
        return (
            len(result.get("risk_evidence") or [])
            + len(result.get("risk_frames") or [])
            + len(result.get("risk_images") or [])
        )

    def _loads_json(self, value, fallback):
        if not value:
            return fallback
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return fallback

    @staticmethod
    def _has_jobs_table(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone()
        return row is not None

    @classmethod
    def _job_is_archived(cls, conn: sqlite3.Connection, job_id: str) -> bool:
        if not cls._has_jobs_table(conn):
            return False
        row = conn.execute("SELECT archived FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return bool(row and row["archived"])


class BatchWriter:
    def __init__(
        self,
        *,
        job_id: str,
        platform: str,
        keyword: str,
        category: str = "",
        root: Path | None = None,
        batch_size: int | None = None,
        flush_seconds: float | None = None,
    ):
        from backend.investigation_creation.execution_health import current_health
        self._execution_health = current_health()
        self.job_id = job_id
        self.platform = platform
        self.keyword = keyword
        self.category = category
        self.root = root or (settings.outputs_dir / job_id)
        self.batch_dir = self.root / "batches"
        self.batch_dir.mkdir(parents=True, exist_ok=True)
        self.batch_size = max(1, batch_size or settings.batch_size)
        self.flush_seconds = max(1.0, flush_seconds or settings.batch_flush_seconds)
        self._lock = threading.Lock()
        existing_numbers = []
        for path in self.batch_dir.glob("batch_*.json"):
            try:
                existing_numbers.append(int(path.stem.removeprefix("batch_")))
            except ValueError:
                continue
        self._batch_no = max(existing_numbers, default=0)
        self._items: list[dict] = []
        self._comments_by_id: dict[str, dict] = {}
        self._started_at = monotonic()

    def add(self, contents: Iterable[dict], comments: Iterable[dict]) -> list[Path]:
        with self._lock:
            item_ids = set()
            for item in contents:
                item_id = content_identity(item, self.platform)
                if not item_id:
                    continue
                item_ids.add(item_id)
                item = dict(item)
                source = item.get("collection_route_provenance")
                if source is not None:
                    item["collection_route_provenance"] = _validated_collection_source(source)
                self._items.append(item)

            if not item_ids:
                item_ids = {
                    content_identity(item, self.platform)
                    for item in self._items
                    if content_identity(item, self.platform)
                }

            if item_ids:
                for comment in comments:
                    if comment_content_identity(comment, self.platform) not in item_ids:
                        continue
                    comment_id = str(comment.get("comment_id") or id(comment))
                    self._comments_by_id[comment_id] = comment

            if len(self._items) >= self.batch_size:
                return [self._flush_locked("size")]
            return []

    def flush_due(self, *, force: bool = False) -> list[Path]:
        with self._lock:
            if not self._items:
                return []
            elapsed = monotonic() - self._started_at
            if not force and elapsed < self.flush_seconds:
                return []
            return [self._flush_locked("force" if force else "timeout")]

    def _flush_locked(self, reason: str) -> Path:
        self._batch_no += 1
        batch_name = f"batch_{self._batch_no:06d}.json"
        final_path = self.batch_dir / batch_name
        payload = {
            "task_id": self.job_id,
            "platform": self.platform,
            "category": self.category,
            "keyword": self.keyword,
            "batch_no": self._batch_no,
            "created_at": utc_now(),
            "flush_reason": reason,
            "item_count": len(self._items),
            "comment_count": len(self._comments_by_id),
            "items": self._items,
            "comments": list(self._comments_by_id.values()),
        }
        from backend.investigation_creation.execution_health import publish_json
        publish_json(final_path, payload, health=self._execution_health)
        self._items = []
        self._comments_by_id = {}
        self._started_at = monotonic()
        return final_path


class IngestionStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or (settings.data_dir / "audit_index.sqlite3")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._task_scopes: dict[str, tuple[str, str]] = {}
        self._init_db()

    def bind_task_scope(self, task_id: str, platform: str, content_key: str) -> None:
        """Bind a verified single-post Job to task-only evidence for this reader.

        Callers derive this scope from the verified frozen Run, never a batch.
        Reconstructed readers must establish the same scope before consumption.
        """
        if not task_id or platform != 'dy' or not isinstance(content_key, str) or not content_key.isdecimal():
            raise ValueError('invalid single-post evidence scope')
        with self._lock:
            scope = (platform, content_key)
            if task_id in self._task_scopes and self._task_scopes[task_id] != scope:
                raise ValueError('single-post evidence scope changed')
            self._task_scopes[task_id] = scope

    def _task_scope(self, task_id, platform=None, content_key=None):
        scope = self._task_scopes.get(task_id)
        if scope is not None and ((platform is not None and platform != scope[0])
                or (content_key is not None and content_key != scope[1])):
            raise ValueError('content differs from single-post evidence scope')
        return scope

    @staticmethod
    def validate_task_evidence(task_id, platform, content_key, payload, *, task_content_id=0):
        """Read-only check shared by ingestion, resume and report readers."""
        from .geographic_media import TriageMediaReadiness
        try:
            if (not isinstance(payload, dict) or payload.get('task_id') != task_id
                    or payload.get('platform') != platform):
                raise ValueError('raw payload belongs to another task or platform')
            item, comments = payload.get('item'), payload.get('comments')
            if (not isinstance(item, dict) or content_identity(item, platform) != content_key
                    or not isinstance(comments, list)
                    or any(not isinstance(comment, dict) or comment_content_identity(comment, platform) != content_key
                           for comment in comments)):
                raise ValueError('raw item or comments differ from the single-post target')
            TriageMediaReadiness.validate_item_binding(item, task_id, platform, content_key)
            source = payload.get('collection_route_provenance')
            if source is not None and (not isinstance(source, dict) or source.get('source_task_id') != task_id):
                raise ValueError('collection source belongs to another task')
        except (ValueError, TypeError, KeyError, RuntimeError) as exc:
            raise SelectedContentPayloadUnavailableError(task_content_id, str(exc)) from exc

    def _connect(self) -> sqlite3.Connection:
        from backend.investigation_creation.execution_health import FencedConnection
        conn = sqlite3.connect(self.db_path, factory=FencedConnection)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _valid_raw_payload(path: Path, platform: str, content_key: str) -> bool:
        try:
            if not path.is_file():
                return False
            payload = json.loads(path.read_text(encoding="utf-8"))
            item = payload.get("item") if isinstance(payload, dict) else None
            return isinstance(item, dict) and content_identity(item, platform) == content_key
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
            return False

    def reusable_content_keys(self, platform: str, content_keys: list[str]) -> set[str]:
        """Return only indexed, complete content whose payload still validates."""
        keys = sorted({str(key).strip() for key in content_keys if str(key).strip()})
        if not keys:
            return set()
        placeholders = ",".join("?" for _ in keys)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT content_key, raw_item_path FROM contents "
                f"WHERE platform = ? AND content_key IN ({placeholders}) "
                "AND collection_status = 'complete'",
                [platform, *keys],
            ).fetchall()
        return {
            str(row["content_key"])
            for row in rows
            if self._valid_raw_payload(Path(str(row["raw_item_path"] or "")), platform, str(row["content_key"]))
        }

    def analyzed_content_keys(self, platform: str, content_keys: list[str]) -> set[str]:
        """Content already analyzed by any task; triage must skip these candidates."""
        keys = sorted({str(key).strip() for key in content_keys if str(key).strip()})
        if not keys:
            return set()
        placeholders = ",".join("?" for _ in keys)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT content_key FROM contents WHERE platform = ? AND analyze_status = 'completed' "
                f"AND content_key IN ({placeholders})",
                [platform, *keys],
            ).fetchall()
        return {str(row["content_key"]) for row in rows}

    def mark_collection_status(
        self,
        platform: str,
        content_key: str,
        status: str,
        *,
        config: dict | None = None,
        comments_count: int | None = None,
        get_sub_comment: bool | None = None,
    ) -> None:
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE contents SET collection_status = ?, collection_config_json = ?, "
                "collected_at = CASE WHEN ? = 'complete' THEN COALESCE(collected_at, ?) ELSE collected_at END, "
                "comments_count = COALESCE(?, comments_count), get_sub_comment = COALESCE(?, get_sub_comment), last_seen_at = ? "
                "WHERE platform = ? AND content_key = ?",
                (
                    status,
                    json.dumps(config, ensure_ascii=False, sort_keys=True) if config is not None else None,
                    status,
                    now,
                    comments_count,
                    int(bool(get_sub_comment)) if get_sub_comment is not None else None,
                    now,
                    platform,
                    content_key,
                ),
            )

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ingest_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    batch_path TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    processed_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    processed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS contents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    content_key TEXT NOT NULL,
                    note_id TEXT,
                    url TEXT,
                    title TEXT,
                    raw_item_path TEXT,
                    collection_status TEXT NOT NULL DEFAULT 'complete',
                    collection_config_json TEXT,
                    collected_at TEXT,
                    comments_count INTEGER NOT NULL DEFAULT 0,
                    get_sub_comment INTEGER,
                    analyze_status TEXT NOT NULL DEFAULT 'queued',
                    result_path TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    UNIQUE(platform, content_key)
                );

                CREATE TABLE IF NOT EXISTS content_matches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content_id INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    category TEXT,
                    keyword TEXT,
                    matched_at TEXT NOT NULL,
                    UNIQUE(content_id, task_id, category, keyword)
                );

                CREATE TABLE IF NOT EXISTS task_contents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    content_id INTEGER NOT NULL,
                    analyze_status TEXT NOT NULL DEFAULT 'queued',
                    raw_item_path TEXT,
                    result_path TEXT,
                    audit_result_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(task_id, content_id)
                );

                CREATE INDEX IF NOT EXISTS idx_task_contents_task_status
                ON task_contents(task_id, analyze_status);
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_contents)").fetchall()}
            content_columns = {row["name"] for row in conn.execute("PRAGMA table_info(contents)").fetchall()}
            for column, definition in {
                "collection_status": "TEXT NOT NULL DEFAULT 'complete'",
                "collection_config_json": "TEXT",
                "collected_at": "TEXT",
                "comments_count": "INTEGER NOT NULL DEFAULT 0",
                "get_sub_comment": "INTEGER",
            }.items():
                if column not in content_columns:
                    conn.execute(f"ALTER TABLE contents ADD COLUMN {column} {definition}")
            for column, definition in {
                "raw_item_path": "TEXT",
                "result_path": "TEXT",
                "audit_result_id": "INTEGER",
                "use_context_json": "TEXT",
            }.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE task_contents ADD COLUMN {column} {definition}")
            conn.execute(
                """
                INSERT OR IGNORE INTO task_contents
                    (task_id, content_id, analyze_status, raw_item_path, result_path, audit_result_id, created_at, updated_at)
                SELECT
                    m.task_id,
                    m.content_id,
                    COALESCE(c.analyze_status, 'queued'),
                    c.raw_item_path,
                    c.result_path,
                    NULL,
                    MIN(m.matched_at),
                    MAX(m.matched_at)
                FROM content_matches m
                JOIN contents c ON c.id = m.content_id
                GROUP BY m.task_id, m.content_id
                """
            )

    def ingest_batch(self, batch_path: Path, raw_items_dir: Path, *,
                     media_source_task_id: str | None = None) -> list[dict]:
        from backend.investigation_creation.execution_health import publish_json
        batch_path = batch_path.resolve()
        raw_items_dir.mkdir(parents=True, exist_ok=True)
        payload = json.loads(batch_path.read_text(encoding="utf-8"))
        platform = str(payload.get("platform") or "")
        task_id = str(payload.get("task_id") or "")
        scope = self._task_scope(task_id, platform)
        if scope is not None:
            items = payload.get('items')
            if not isinstance(items, list) or len(items) != 1 or media_source_task_id not in (None, task_id):
                raise ValueError('single-post batch must contain its own one prepared capture')
            self.validate_task_evidence(task_id, *scope,
                dict(payload, item=items[0]))
        category = str(payload.get("category") or "")
        keyword = str(payload.get("keyword") or "")
        comments = payload.get("comments") or []
        comments_by_content: dict[str, list[dict]] = {}
        for comment in comments:
            comments_by_content.setdefault(comment_content_identity(comment, platform), []).append(comment)

        queued: list[dict] = []
        now = utc_now()
        with self._lock, self._connect() as conn:
            existing_batch = conn.execute(
                "SELECT status FROM ingest_batches WHERE batch_path = ?",
                (str(batch_path),),
            ).fetchone()
            if existing_batch and existing_batch["status"] == "completed":
                return []

            conn.execute(
                """
                INSERT OR IGNORE INTO ingest_batches
                    (task_id, batch_path, status, item_count, processed_count, created_at)
                VALUES (?, ?, 'processing', ?, 0, ?)
                """,
                (task_id, str(batch_path), len(payload.get("items") or []), now),
            )
            conn.execute(
                "UPDATE ingest_batches SET status = 'processing' WHERE batch_path = ?",
                (str(batch_path),),
            )

            processed = 0
            for item in payload.get("items") or []:
                content_key = content_identity(item, platform)
                if not content_key:
                    continue
                uploaded = platform == "local" and isinstance(item.get("upload_attachment"), dict)
                prepared_binding = None
                if "triage_media_binding" in item:
                    from .geographic_media import TriageMediaReadiness
                    prepared_binding = TriageMediaReadiness.validate_item_binding(
                        item, media_source_task_id or task_id, platform, content_key)
                item_keyword = str(item.get("source_keyword") or keyword)
                note_id = str(item.get("note_id") or item.get("aweme_id") or item.get("video_id") or "")
                url = str(item.get("note_url") or item.get("aweme_url") or item.get("video_url") or "")
                title = str(item.get("title") or item.get("desc") or "")
                content_comments = comments_by_content.get(content_key, [])
                raw_path = raw_items_dir / f"{safe_part(platform)}_{safe_part(content_key)}.json"
                canonical_raw_path = raw_path
                if prepared_binding is not None:
                    from .scoped_selection import digest
                    raw_path = raw_path.with_name(
                        f"{raw_path.stem}.triage-{digest(prepared_binding)}.json")
                provenance = item.get("collection_route_provenance")
                if provenance is not None:
                    provenance = _validated_collection_source(provenance)
                raw_payload = {
                    "task_id": task_id,
                    "platform": platform,
                    "category": category,
                    "keyword": item_keyword,
                    "source_batch": str(batch_path),
                    "item": item,
                    "comments": content_comments,
                    "collection_route_provenance": provenance,
                }

                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO contents
                        (platform, content_key, note_id, url, title, raw_item_path, collection_status, analyze_status, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                        (platform, content_key, note_id, '' if scope else url, '' if scope else title,
                         '' if scope or uploaded else str(canonical_raw_path), 'pending' if scope else 'complete', now, now),
                )
                inserted = cursor.rowcount == 1
                row = conn.execute(
                    "SELECT id, analyze_status, raw_item_path, result_path, collection_status FROM contents WHERE platform = ? AND content_key = ?",
                    (platform, content_key),
                ).fetchone()
                if not row:
                    continue
                content_id = int(row["id"])
                if prepared_binding is not None or uploaded:
                    previous_task = conn.execute(
                        "SELECT analyze_status, raw_item_path FROM task_contents WHERE task_id = ? AND content_id = ?",
                        (task_id, content_id),
                    ).fetchone()
                    if uploaded and previous_task:
                        raw_path = Path(previous_task["raw_item_path"])
                        saved = json.loads(raw_path.read_text(encoding="utf-8"))
                        if any(saved.get(key) != raw_payload.get(key) for key in
                               ("task_id", "platform", "item", "comments", "keyword", "category")):
                            raise ValueError("uploaded task evidence is immutable")
                    # Once claimed, the task's evidence and its audit association
                    # cannot be replaced by a later capture of the same post.
                    if previous_task and previous_task["analyze_status"] not in {"queued", "failed"}:
                        processed += 1
                        continue
                if scope is None and not uploaded and (prepared_binding is None or inserted or row["collection_status"] != "complete"):
                    conn.execute(
                        """
                        UPDATE contents
                        SET last_seen_at = ?, url = COALESCE(NULLIF(?, ''), url), title = COALESCE(NULLIF(?, ''), title)
                        WHERE id = ?
                        """,
                        (now, url, title, content_id),
                    )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO content_matches
                        (content_id, task_id, category, keyword, matched_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (content_id, task_id, category, item_keyword, now),
                )
                conn.execute(
                    """
                    INSERT INTO task_contents
                        (task_id, content_id, analyze_status, raw_item_path, result_path, audit_result_id, created_at, updated_at)
                    VALUES (?, ?, 'queued', ?, NULL, NULL, ?, ?)
                    ON CONFLICT(task_id, content_id) DO UPDATE SET
                        raw_item_path = COALESCE(NULLIF(excluded.raw_item_path, ''), task_contents.raw_item_path),
                        updated_at = excluded.updated_at
                    """,
                    (task_id, content_id, str(raw_path), now, now),
                )
                use_context = {"task_id": task_id, "keyword": item_keyword, "discovered_at": now,
                               "observation_id": provenance.get("observation_id") if provenance else None}
                if prepared_binding is not None and media_source_task_id:
                    use_context["media_source_task_id"] = media_source_task_id
                conn.execute("UPDATE task_contents SET use_context_json = ? WHERE task_id = ? AND content_id = ?",
                             (json.dumps(use_context), task_id, content_id))
                processed += 1
                task_row = conn.execute(
                    """
                    SELECT analyze_status, raw_item_path, result_path
                    FROM task_contents
                    WHERE task_id = ? AND content_id = ?
                    """,
                    (task_id, content_id),
                ).fetchone()
                task_status = str(task_row["analyze_status"] or "queued") if task_row else "queued"
                shared_raw_path = str(row["raw_item_path"] or "")
                shared_complete = row["collection_status"] == "complete" and self._valid_raw_payload(Path(shared_raw_path), platform, content_key)
                task_raw_path = str(task_row["raw_item_path"] or (shared_raw_path if shared_complete else raw_path)) if task_row else str(raw_path)

                # Prepared selections bind local media to this task's exact
                # capture. Shared evidence remains immutable, but cannot replace
                # the new task's item, comments, source or media identity.
                if prepared_binding is not None or uploaded:
                    if raw_path.exists():
                        saved = json.loads(raw_path.read_text(encoding="utf-8"))
                        if any(saved.get(key) != raw_payload.get(key) for key in
                               ("task_id", "platform", "item", "comments", "collection_route_provenance")):
                            raise ValueError("prepared selection evidence changed for the same media binding")
                        raw_payload = saved
                    else:
                        publish_json(raw_path, raw_payload, health=conn.execution_health)
                    task_raw_path = str(raw_path)
                elif not shared_complete or inserted:
                    publish_json(raw_path, raw_payload, health=conn.execution_health)
                    task_raw_path = str(raw_path)
                if scope is None and not uploaded and (not shared_complete or inserted):
                    if prepared_binding is not None:
                        # Shared content carries evidence, never a task-local media capability.
                        shared_payload = {**raw_payload, "item": {
                            key: value for key, value in raw_payload["item"].items()
                            if key != "triage_media_binding"}}
                        publish_json(canonical_raw_path, shared_payload, health=conn.execution_health)
                    conn.execute(
                        "UPDATE contents SET raw_item_path = ?, collection_status = 'complete', "
                        "collected_at = COALESCE(collected_at, ?), comments_count = ?, get_sub_comment = ? WHERE id = ?",
                        (str(canonical_raw_path), now, len(content_comments), int(bool(payload.get("get_sub_comment"))) if "get_sub_comment" in payload else None, content_id),
                    )
                elif prepared_binding is None and not uploaded:
                    conn.execute(
                        "UPDATE task_contents SET raw_item_path = ? WHERE task_id = ? AND content_id = ?",
                        (shared_raw_path, task_id, content_id),
                    )
                if shared_complete and not inserted and prepared_binding is None and not uploaded:
                    task_raw_path = shared_raw_path
                    raw_payload = json.loads(Path(shared_raw_path).read_text(encoding="utf-8"))
                if task_status in {"queued", "failed"}:
                    queued.append({
                        "content_id": content_id,
                        "platform": platform,
                        "content_key": content_key,
                        "item": self._source_item(raw_payload, use_context.get("media_source_task_id") or task_id),
                        "comments": raw_payload.get("comments") or [],
                        "collection_route_provenance": raw_payload.get("collection_route_provenance"),
                        "use_context": use_context,
                        "raw_item_path": task_raw_path,
                        "should_analyze": True,
                    })

            conn.execute(
                """
                UPDATE ingest_batches
                SET status = 'completed', processed_count = ?, processed_at = ?
                WHERE batch_path = ?
                """,
                (processed, utc_now(), str(batch_path)),
            )
        return queued

    def pending_for_task(self, task_id: str, limit: int = 0) -> list[dict]:
        if self._task_scope(task_id) is not None:
            members, refs = self.validated_selection_for_task(task_id)
            queued = [dict(ref, should_analyze=True) for member, ref in zip(members, refs)
                      if member['analyze_status'] in {'queued', 'failed'}]
            return queued[:limit] if limit > 0 else queued
        sql = """
            SELECT
                c.id,
                c.platform,
                c.content_key,
                COALESCE(NULLIF(tc.raw_item_path, ''), c.raw_item_path) AS raw_item_path,
                tc.use_context_json
            FROM task_contents tc
            JOIN contents c ON c.id = tc.content_id
            WHERE tc.task_id = ?
              AND tc.analyze_status IN ('queued', 'failed')
            GROUP BY c.id
            ORDER BY tc.created_at ASC
        """
        params: list[object] = [task_id]
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)

        queued: list[dict] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        for row in rows:
            raw_path = Path(str(row["raw_item_path"] or ""))
            if not raw_path.exists():
                continue
            payload = json.loads(raw_path.read_text(encoding="utf-8"))
            self._verify_geographic_evidence(task_id, int(row["id"]), raw_path, payload)
            queued.append({
                "content_id": int(row["id"]),
                "platform": str(row["platform"]),
                "content_key": str(row["content_key"]),
                "item": self._source_item(payload,
                    json.loads(row["use_context_json"] or "{}").get("media_source_task_id") or task_id),
                "collection_route_provenance": payload.get("collection_route_provenance"),
                "comments": payload.get("comments") or [],
                "raw_item_path": str(raw_path),
                "should_analyze": True,
            })
        return queued

    def refs_for_task(self, task_id: str, limit: int = 0) -> list[dict]:
        if self._task_scope(task_id) is not None:
            return self.validated_refs_for_task(task_id, limit=limit)
        memberships = self.selection_membership_for_task(task_id, limit=limit)
        refs: list[dict] = []
        for membership in memberships:
            raw_path = Path(str(membership["raw_item_path"] or ""))
            if not raw_path.exists():
                continue
            payload = json.loads(raw_path.read_text(encoding="utf-8"))
            self._verify_geographic_evidence(task_id, membership["content_id"], raw_path, payload)
            refs.append(self._ref_from_payload(membership, payload, raw_path, task_id))
        return refs

    def selection_membership_for_task(self, task_id: str, limit: int = 0, *, complete_only: bool = False) -> list[dict]:
        """Return the frozen SQL selection without consulting raw payload files."""
        scope = self._task_scope(task_id)
        raw_column = "tc.raw_item_path" if scope is not None else "COALESCE(NULLIF(tc.raw_item_path, ''), c.raw_item_path)"
        sql = f"""
            SELECT
                tc.id AS task_content_id,
                tc.content_id,
                COALESCE(c.platform, '') AS platform,
                COALESCE(c.content_key, '') AS content_key,
                tc.analyze_status,
                {raw_column} AS raw_item_path,
                tc.result_path,
                tc.audit_result_id,
                tc.use_context_json
            FROM task_contents tc
            LEFT JOIN contents c ON c.id = tc.content_id
            WHERE tc.task_id = ?
        """
        if complete_only and scope is None:
            sql += " AND c.collection_status = 'complete'"
        sql += " ORDER BY tc.id ASC"
        params: list[object] = [task_id]
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        return [
            {
                "task_content_id": int(row["task_content_id"]),
                "content_id": int(row["content_id"]),
                "platform": str(row["platform"] or ""),
                "content_key": str(row["content_key"] or ""),
                "analyze_status": str(row["analyze_status"] or "queued"),
                "raw_item_path": str(row["raw_item_path"] or ""),
                "result_path": str(row["result_path"] or ""),
                "audit_result_id": row["audit_result_id"],
                "use_context": json.loads(row["use_context_json"] or "{}"),
            }
            for row in rows
        ]

    def validated_refs_for_task(self, task_id: str, limit: int = 0) -> list[dict]:
        return self.validated_selection_for_task(task_id, limit=limit)[1]

    def validated_selection_for_task(
        self, task_id: str, limit: int = 0, *, complete_only: bool = False
    ) -> tuple[list[dict], list[dict]]:
        """Hydrate every selected SQL member or fail closed with a stable error."""
        memberships = self.selection_membership_for_task(task_id, limit=limit, complete_only=complete_only)
        refs: list[dict] = []
        for membership in memberships:
            task_content_id = int(membership["task_content_id"])
            raw_item_path = str(membership["raw_item_path"] or "")
            if not raw_item_path:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "raw_item_path is empty"
                )
            raw_path = Path(raw_item_path)
            try:
                is_file = raw_path.is_file()
            except OSError as exc:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id,
                    f"raw item cannot be inspected: {exc.__class__.__name__}",
                ) from exc
            if not is_file:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "raw item is not a readable regular file"
                )
            try:
                raw_text = raw_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, f"raw item cannot be read: {exc.__class__.__name__}"
                ) from exc
            try:
                payload = json.loads(raw_text)
            except (json.JSONDecodeError, TypeError) as exc:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "raw item is not valid JSON"
                ) from exc
            if not isinstance(payload, dict):
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "raw payload root is not an object"
                )
            item = payload.get("item")
            if not isinstance(item, dict):
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "raw payload item is not an object"
                )
            platform = str(membership["platform"] or "")
            content_key = str(membership["content_key"] or "")
            if not platform or not content_key:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "SQL content identity is incomplete"
                )
            if content_identity(item, platform) != content_key:
                raise SelectedContentPayloadUnavailableError(
                    task_content_id, "raw payload identity does not match SQL selection"
                )
            if platform == "local" and isinstance(item.get("upload_attachment"), dict):
                if payload.get("task_id") != task_id:
                    raise SelectedContentPayloadUnavailableError(
                        task_content_id, "uploaded payload belongs to another task"
                    )
            scope = self._task_scope(task_id)
            if scope is not None:
                if (platform, content_key) != scope or (membership.get('use_context') or {}).get('media_source_task_id') not in (None, task_id):
                    raise SelectedContentPayloadUnavailableError(task_content_id, 'selection differs from single-post evidence scope')
                self.validate_task_evidence(task_id, *scope, payload, task_content_id=task_content_id)
            self._verify_geographic_evidence(task_id, membership["content_id"], raw_path, payload)
            refs.append(self._ref_from_payload(membership, payload, raw_path, task_id))
        return memberships, refs

    def _verify_geographic_evidence(self, task_id, content_id, path, payload):
        from .geographic_delivery import verify_geographic_evidence
        with self._lock, self._connect() as conn:
            verify_geographic_evidence(conn, task_id, content_id, path, payload)

    @staticmethod
    def _source_item(payload: dict, media_source_task_id: str | None = None) -> dict:
        item = dict(payload.get("item") or {})
        binding = item.get("triage_media_binding")
        if media_source_task_id is not None and isinstance(binding, dict) and binding.get("job_id") != media_source_task_id:
            # Historical shared payloads may predate separation of task-local media.
            item.pop("triage_media_binding", None)
        # The raw top-level source is authoritative, including historical unknown.
        item["collection_route_provenance"] = payload.get("collection_route_provenance")
        return item

    @staticmethod
    def _ref_from_payload(membership: dict, payload: dict, raw_path: Path, task_id: str | None = None) -> dict:
        item = payload.get("item")
        comments = payload.get("comments")
        return {
            "task_content_id": int(membership["task_content_id"]),
            "content_id": int(membership["content_id"]),
            "platform": str(membership["platform"]),
            "content_key": str(membership["content_key"]),
            "item": IngestionStore._source_item(payload,
                (membership.get("use_context") or {}).get("media_source_task_id") or task_id),
            "collection_route_provenance": payload.get("collection_route_provenance"),
            "use_context": membership.get("use_context") or {},
            "comments": comments if isinstance(comments, list) else [],
            "raw_item_path": str(raw_path),
            **({"geographic_binding": dict(payload["geographic_binding"])}
               if isinstance(payload.get("geographic_binding"), dict) else {}),
            "result_path": str(membership["result_path"] or ""),
            "audit_result_id": membership["audit_result_id"],
            "analyze_status": str(membership["analyze_status"] or "queued"),
            "should_analyze": str(membership["analyze_status"] or "queued")
            in {"queued", "failed"},
        }

    def stats_for_task(self, task_id: str) -> dict:
        with self._lock, self._connect() as conn:
            status_rows = conn.execute(
                """
                SELECT tc.analyze_status, COUNT(DISTINCT tc.content_id) AS count
                FROM task_contents tc
                WHERE tc.task_id = ?
                GROUP BY tc.analyze_status
                """,
                (task_id,),
            ).fetchall()
            batch_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS batch_count,
                    COALESCE(SUM(processed_count), 0) AS processed_count,
                    COALESCE(SUM(item_count), 0) AS item_count
                FROM ingest_batches
                WHERE task_id = ?
                """,
                (task_id,),
            ).fetchone()

        by_status = {str(row["analyze_status"] or "unknown"): int(row["count"] or 0) for row in status_rows}
        ingested = sum(by_status.values())
        queued = by_status.get("queued", 0)
        analyzing = by_status.get("analyzing", 0)
        completed = by_status.get("completed", 0)
        failed = by_status.get("failed", 0)
        pending = queued + failed
        return {
            "ingested_count": ingested,
            "queued_analysis_count": queued,
            "pending_analysis_count": pending,
            "analyzing_count": analyzing,
            "completed_analysis_count": completed,
            "failed_analysis_count": failed,
            "analysis_status_counts": by_status,
            "batch_count": int(batch_row["batch_count"] or 0) if batch_row else 0,
            "batch_item_count": int(batch_row["item_count"] or 0) if batch_row else 0,
            "batch_processed_count": int(batch_row["processed_count"] or 0) if batch_row else 0,
        }

    def mark_content_status(
        self,
        platform: str,
        content_key: str,
        status: str,
        result_path: str = "",
        *,
        task_id: str = "",
        audit_result_id: int | None = None,
    ) -> None:
        if self._task_scope(task_id, platform, content_key) is not None:
            return self.mark_task_content_status(task_id, platform, content_key, status,
                result_path=result_path, audit_result_id=audit_result_id)
        def write(conn):
            conn.execute(
                """
                UPDATE contents
                SET analyze_status = ?, result_path = COALESCE(NULLIF(?, ''), result_path), last_seen_at = ?
                WHERE platform = ? AND content_key = ?
                """,
                (status, result_path, utc_now(), platform, content_key),
            )
            if task_id:
                row = conn.execute(
                    "SELECT id FROM contents WHERE platform = ? AND content_key = ?",
                    (platform, content_key),
                ).fetchone()
                if row:
                    conn.execute(
                        """
                        UPDATE task_contents
                        SET analyze_status = ?,
                            result_path = COALESCE(NULLIF(?, ''), result_path),
                            audit_result_id = COALESCE(?, audit_result_id),
                            updated_at = ?
                        WHERE task_id = ? AND content_id = ?
                            """,
                        (status, result_path, audit_result_id, utc_now(), task_id, int(row["id"])),
                    )

        run_sql_transaction(self._connect, write, lock=self._lock,
                            reason="analysis_status_database")

    def claim_content_for_analysis(
        self,
        task_id: str,
        platform: str,
        content_key: str,
        *,
        analyze_limit: int = 0,
        retry_check: Callable[[], bool] | None = None,
    ) -> bool | None:
        """Atomically claim one task/content row for a single analysis worker.

        ``None`` means the content has not reached durable task membership yet;
        callers on the legacy direct-stream path may continue in-memory.
        """
        if not task_id or not content_key:
            return False
        from backend.investigation_creation.execution_health import current_health
        health = current_health()
        controller = (getattr(health, 'collection_wait_controller', None)
                      if health is not None and getattr(health, 'collection_wait_enabled', True)
                      else None)
        retry_allowed = (controller is not None and controller.health is health
                         and callable(retry_check))
        from .collection_wait import RecoveryWaitExhausted
        scope = self._task_scope(task_id, platform, content_key)

        def write(conn):
            row = conn.execute(
                "SELECT id FROM contents WHERE platform = ? AND content_key = ?",
                (platform, content_key),
            ).fetchone()
            if not row:
                return False if scope is not None else None
            content_id = int(row["id"])
            membership = conn.execute(
                "SELECT analyze_status FROM task_contents WHERE task_id = ? AND content_id = ?",
                (task_id, content_id),
            ).fetchone()
            if not membership:
                return False if scope is not None else None
            if str(membership["analyze_status"] or "") not in {"queued", "failed"}:
                return False
            if analyze_limit > 0:
                claimed = conn.execute(
                    """
                    SELECT COUNT(DISTINCT content_id) AS count
                    FROM task_contents
                    WHERE task_id = ? AND analyze_status IN ('analyzing', 'completed')
                    """,
                    (task_id,),
                ).fetchone()
                if int(claimed["count"] or 0) >= analyze_limit:
                    return False
            cursor = conn.execute(
                """
                UPDATE task_contents
                SET analyze_status = 'analyzing', updated_at = ?
                WHERE task_id = ? AND content_id = ?
                  AND analyze_status IN ('queued', 'failed')
                """,
                (utc_now(), task_id, content_id),
            )
            if cursor.rowcount != 1:
                return False
            if scope is None:
                conn.execute(
                    """
                    UPDATE contents
                    SET analyze_status = 'analyzing', last_seen_at = ?
                    WHERE id = ?
                    """,
                    (utc_now(), content_id),
                )
            return True

        try:
            return run_sql_transaction(
                self._connect, write, lock=self._lock,
                retry_check=retry_check, reason="analysis_claim_database",
                retry_allowed=retry_allowed,
            )
        except RecoveryWaitExhausted as error:
            from .collection_recovery_runner import RecoveryDeferred
            raise RecoveryDeferred(error.reason) from error

    def mark_task_content_status(
        self,
        task_id: str,
        platform: str,
        content_key: str,
        status: str,
        result_path: str = "",
        audit_result_id: int | None = None,
    ) -> None:
        if not task_id or not content_key:
            return
        self._task_scope(task_id, platform, content_key)
        def write(conn):
            row = conn.execute(
                "SELECT id FROM contents WHERE platform = ? AND content_key = ?",
                (platform, content_key),
            ).fetchone()
            if not row:
                return
            conn.execute(
                """
                UPDATE task_contents
                SET analyze_status = ?,
                    result_path = COALESCE(NULLIF(?, ''), result_path),
                    audit_result_id = COALESCE(?, audit_result_id),
                    updated_at = ?
                WHERE task_id = ? AND content_id = ?
                """,
                (status, result_path, audit_result_id, utc_now(), task_id, int(row["id"])),
            )

        run_sql_transaction(self._connect, write, lock=self._lock,
                            reason="analysis_status_database")

    def reset_analyzing_for_task(self, task_id: str) -> int:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE task_contents
                SET analyze_status = 'queued', updated_at = ?
                WHERE task_id = ?
                  AND analyze_status = 'analyzing'
                """,
                (utc_now(), task_id),
            )
            return int(cursor.rowcount or 0)

    def reset_all_analyzing(self, *, is_worker_managed: Callable[[str], bool] | None = None) -> int:
        """Requeue legacy analysis only; durable Run leases belong to their worker."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            tasks = conn.execute(
                "SELECT DISTINCT task_id FROM task_contents WHERE analyze_status='analyzing'"
            ).fetchall()
            recovered = 0
            for task in tasks:
                task_id = str(task["task_id"])
                if is_worker_managed is not None and is_worker_managed(task_id):
                    continue
                cursor = conn.execute(
                    """
                    UPDATE task_contents
                    SET analyze_status = 'queued', updated_at = ?
                    WHERE task_id = ? AND analyze_status = 'analyzing'
                    """,
                    (utc_now(), task_id),
                )
                recovered += int(cursor.rowcount or 0)
            # Global content can also belong to an active durable task.
            return recovered
