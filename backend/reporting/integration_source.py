from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from backend.audit_agent.manual_review import blocked_review_fields
from backend.domain.contracts import SourceFormat, SupportType
from backend.domain.evidence_adapter import EvidenceAdapter, EvidenceContext
from backend.domain.identity import make_evidence_id, make_finding_id, stable_hash
from backend.reporting.sqlite_snapshot import SQLITE_BACKUP_DIGEST, sqlite_snapshot
from hermes_m0.source_projection import (
    normalize_source_id,
    normalize_source_text,
    read_verified_raw_item,
    unix_timestamp,
    utc_timestamp,
)


TASK_ID = "3ad102e072f6"
BASELINE_TASK_ID = "2272c3692807"

MANUAL_REVIEW_EXPECTED = {
    "7536935733123763497": ("low", 1),
    "7632593025227203327": ("none", 0),
    "7636196225720562367": ("low", 1),
    "7636783717638666858": ("high", 7),
    "7637069400713867846": ("high", 8),
    "7637134122841831507": ("none", 0),
    "7637340745296418486": ("medium", 5),
    "7656203227280728554": ("medium", 2),
    "7656655127848140137": ("medium", 1),
    "7656656385367487942": ("medium", 1),
    "7656658969469181318": ("medium", 1),
    "7660739864656707327": ("none", 0),
}


def _json(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return default


def source_sha256(path: Path) -> str:
    """Hash a closed, immutable artifact, never an active SQLite database."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class SnapshotPost:
    ref: str
    canonical_key: str
    revision: str
    payload: dict[str, Any]
    payload_hash: str


@dataclass(frozen=True)
class SnapshotFinding:
    ref: str
    audit_result_id: int
    post_ref: str
    payload: dict[str, Any]
    payload_hash: str


@dataclass(frozen=True)
class SnapshotEvidence:
    ref: str
    audit_result_id: int
    post_ref: str
    finding_ref: str
    support_type: str
    source_formats: tuple[str, ...]
    payload: dict[str, Any]
    payload_hash: str


@dataclass(frozen=True)
class ImmutableReportSnapshot:
    snapshot_ref: str
    task_id: str
    display_name: str
    source_db_sha256: str
    source_revision: str
    audit_config_revision_id: str
    posts: tuple[SnapshotPost, ...]
    findings: tuple[SnapshotFinding, ...]
    evidence: tuple[SnapshotEvidence, ...]
    relation_hash: str
    snapshot_hash: str
    statistics: dict[str, Any]

    @property
    def post_by_ref(self) -> dict[str, SnapshotPost]:
        return {item.ref: item for item in self.posts}

    @property
    def finding_by_ref(self) -> dict[str, SnapshotFinding]:
        return {item.ref: item for item in self.findings}

    @property
    def evidence_by_ref(self) -> dict[str, SnapshotEvidence]:
        return {item.ref: item for item in self.evidence}


def validate_single_post_result(task_id, configuration, membership, ref, result):
    """Match a task's completed result to the exact evidence selected for it."""
    key = configuration['post_url'].rsplit('/', 1)[-1]
    if (not result or str(result.get('id')) != str(membership.get('audit_result_id'))
            or result.get('job_id') != task_id or result.get('platform') != 'dy'
            or result.get('content_key') != key or result.get('content_id') != membership['content_id']
            or result.get('audit_config_revision_id') != configuration['_verified_audit_config_revision_id']):
        raise ValueError('single-post result does not belong to the frozen task and selection')
    item = ref['item']
    if str(result.get('desc') or '') != str(item.get('desc') or ''):
        raise ValueError('single-post result text differs from task evidence')
    def comments(values):
        if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
            raise ValueError('single-post comments must be an array of objects')
        return sorted((str(value.get('comment_id') or value.get('id') or f'{key}:comment:{index + 1}'),
                       str(value.get('content') or value.get('text') or '').strip())
                      for index, value in enumerate(values))
    if comments(result.get('comments')) != comments(ref['comments']):
        raise ValueError('single-post result comments differ from task evidence')


class CanonicalReportSource:
    """Read the live audit projection, including committed WAL data, read-only."""

    def __init__(self, db_path: Path, outputs_dir: Path, *, task_id=None, verified_execution=None):
        self.db_path = db_path.resolve()
        self.outputs_dir = outputs_dir.resolve()
        self._verified_task_id = task_id
        self._verified_execution = deepcopy(verified_execution)
        if not self.db_path.is_file():
            raise FileNotFoundError(self.db_path)

    def task_configuration(self, task_id):
        """Recheck the caller's verified Run against the frozen resource database."""
        from backend.audit_agent.job_store import JobStore
        from backend.audit_agent.audit_policy_store import TaskAuditConfigRevisionStore
        from backend.investigation_creation.frozen import verified_job_configuration
        with closing(self.connect()) as connection:
            has_jobs = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
            row = connection.execute('SELECT * FROM jobs WHERE id=?', (task_id,)).fetchone() if has_jobs else None
            configured = self._verified_execution if self._verified_task_id == task_id else None
            if (row is None or dict(row).get('crawl_mode') not in {'detail', 'upload'}) and not configured:
                return None
            if row is None or not configured or configured.get('crawl_mode') not in {'detail', 'upload'}:
                raise ValueError('task-scoped report requires a verified frozen Run')
            job = JobStore.__new__(JobStore)._row_to_job(connection, row, log_limit=0)
            revision = connection.execute('SELECT * FROM task_audit_config_revisions WHERE id=?',
                (job['current_audit_config_revision_id'],)).fetchone()
            revision = TaskAuditConfigRevisionStore.__new__(TaskAuditConfigRevisionStore)._row_to_revision(revision) if revision else None
            configuration = {key: value for key, value in configured.items() if not key.startswith('_verified_')}
            verified = verified_job_configuration(configuration, job, revision)
            if verified['_verified_audit_config_revision_id'] != configured['_verified_audit_config_revision_id']:
                raise ValueError('audit revision changed before report freeze')
            return verified

    def single_post_configuration(self, task_id):
        configuration = self.task_configuration(task_id)
        return configuration if configuration and configuration['crawl_mode'] == 'detail' else None

    def upload_configuration(self, task_id):
        configuration = self.task_configuration(task_id)
        return configuration if configuration and configuration['crawl_mode'] == 'upload' else None

    def upload_selection(self, task_id, configuration, results=None):
        """Reuse the execution input contract against this pinned read-only DB."""
        from backend.investigation_creation.upload_source import validate_selected_upload
        with closing(self.connect()) as connection:
            members = [dict(row) for row in connection.execute(
                'SELECT c.platform,c.content_key,tc.content_id,tc.analyze_status,tc.audit_result_id,tc.raw_item_path '
                'FROM task_contents tc JOIN contents c ON c.id=tc.content_id WHERE tc.task_id=?', (task_id,))]
        refs = []
        for member in members:
            payload = json.loads(Path(member['raw_item_path']).read_text(encoding='utf-8'))
            if payload.get('task_id') != task_id or payload.get('platform') != 'local' or payload.get('comments') != []:
                raise ValueError('uploaded report material belongs to another task or contains comments')
            refs.append(dict(platform=member['platform'], content_key=member['content_key'],
                             item=payload['item'], comments=payload['comments']))
        validate_selected_upload(configuration['upload_manifest'], members, refs, results=results)
        if any(member['analyze_status'] not in {'completed', 'failed'} for member in members):
            raise ValueError('uploaded report analysis is not drained')
        if results is not None:
            by_key = {row['content_key']: row for row in results}
            for member in members:
                if member['analyze_status'] != 'completed':
                    continue
                row = by_key[member['content_key']]
                result = _json(row['result_json'], {})
                if (row['job_id'] != task_id or row['platform'] != 'local'
                        or row['id'] != member['audit_result_id'] or row['content_id'] != member['content_id']
                        or row['audit_config_revision_id'] != configuration['_verified_audit_config_revision_id']
                        or result.get('note_id') != member['content_key'] or result.get('comments')
                        or any((result.get('author') or {}).values())):
                    raise ValueError('uploaded report result differs from its frozen source')
        return members

    def connect(self) -> sqlite3.Connection:
        query = "?mode=ro&immutable=1" if getattr(self, "_frozen_database", False) else "?mode=ro"
        connection = sqlite3.connect(self.db_path.as_uri() + query, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection

    @contextmanager
    def frozen_database(self):
        """Preserve source-specific projections while pinning database reads."""
        with sqlite_snapshot(self.db_path) as (path, digest):
            frozen = copy(self)
            frozen.db_path = path
            frozen._frozen_database = True
            yield frozen, digest

    def task_name(self, task_id: str) -> str:
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT display_name FROM jobs WHERE id = ? AND archived = 0", (task_id,)
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown task: {task_id}")
        return str(row["display_name"] or task_id)

    def has_explicit_creator_target(self, task_id: str) -> bool:
        """Return whether the frozen task was configured around a creator target."""
        with closing(self.connect()) as connection:
            row = connection.execute(
                """
                SELECT crawl_mode, creator_url, creator_id
                FROM jobs WHERE id = ? AND archived = 0
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown task: {task_id}")
        return str(row["crawl_mode"] or "") == "creator" and bool(
            str(row["creator_url"] or row["creator_id"] or "").strip()
        )

    def creator_account_identity(self, task_id: str) -> dict[str, str] | None:
        """Resolve a creator task's configured stable Account identity."""
        with closing(self.connect()) as connection:
            row = connection.execute(
                """
                SELECT platform, crawl_mode, creator_url, creator_id
                FROM jobs WHERE id = ? AND archived = 0
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown task: {task_id}")
        if str(row["crawl_mode"] or "").strip().lower() != "creator":
            return None

        platform = str(row["platform"] or "").strip().lower()
        if platform in {"dy", "douyin"}:
            platform = "douyin"
            source_namespace = "douyin.sec_uid"
        else:
            raise ValueError(
                f"unsupported creator Account identity platform: {platform or 'empty'}"
            )

        configured = str(row["creator_url"] or row["creator_id"] or "").strip()
        if not configured:
            raise ValueError("creator task is missing its configured Account identity")
        parsed = urlparse(configured)
        if parsed.scheme and parsed.netloc:
            segments = [
                unquote(item).strip() for item in parsed.path.split("/") if item
            ]
            try:
                user_index = segments.index("user")
                source_account_key = segments[user_index + 1]
            except (ValueError, IndexError) as exc:
                raise ValueError(
                    "creator URL does not contain a stable Account identity"
                ) from exc
        else:
            source_account_key = configured
        if not source_account_key:
            raise ValueError("creator task has an empty stable Account identity")
        return {
            "platform": platform,
            "source_namespace": source_namespace,
            "source_account_key": source_account_key,
        }

    def config(self, task_id: str) -> dict[str, Any]:
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT * FROM task_audit_config_revisions WHERE job_id = ? ORDER BY version DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        if row is None:
            raise ValueError(f"missing audit config revision for {task_id}")
        return {
            "id": str(row["id"]),
            "version": row["version"],
            "config_hash": row["config_hash"],
            "audit_config": _json(row["audit_config_json"], {}),
            "rule_snapshot": _json(row["rule_snapshot_json"], {}),
            "prompt_profile_snapshot": _json(row["prompt_profile_snapshot_json"], {}),
        }

    def canonical_rows(self, task_id: str) -> list[sqlite3.Row]:
        query = """
        SELECT ar.*, tc.raw_item_path AS tc_raw_item_path,
               tc.created_at AS tc_captured_at
        FROM audit_results AS ar
        JOIN task_contents AS tc
          ON tc.task_id = ar.job_id
         AND tc.audit_result_id = ar.id
         AND tc.analyze_status = 'completed'
        WHERE ar.job_id = ?
        ORDER BY ar.id
        """
        with closing(self.connect()) as connection:
            rows = list(connection.execute(query, (task_id,)))
        keys = [str(row["content_key"] or row["content_id"] or row["id"]) for row in rows]
        if len(keys) != len(set(keys)):
            raise ValueError("canonical audit rows contain duplicate content keys")
        configuration = self.single_post_configuration(task_id)
        if configuration is not None:
            with closing(self.connect()) as connection:
                members = list(connection.execute('SELECT c.platform,c.content_key,tc.audit_result_id,tc.analyze_status '
                    'FROM task_contents tc JOIN contents c ON c.id=tc.content_id WHERE tc.task_id=?', (task_id,)))
            key = configuration['post_url'].rsplit('/', 1)[-1]
            if (len(members) != 1 or len(rows) != 1 or members[0]['platform'] != 'dy'
                    or members[0]['content_key'] != key or members[0]['analyze_status'] != 'completed'
                    or members[0]['audit_result_id'] != rows[0]['id']):
                raise ValueError('single-post report selection differs from frozen target')
        upload = self.upload_configuration(task_id)
        if upload is not None:
            self.upload_selection(task_id, upload, [dict(row) for row in rows])
            order = {asset['id']: index for index, asset in enumerate(upload['upload_manifest']['assets'])}
            rows.sort(key=lambda row: order[row['content_key']])
        return rows

    def single_post_context(self, row):
        configuration = self.single_post_configuration(str(row['job_id']))
        if configuration is None:
            return None
        from backend.audit_agent.ingestion import IngestionStore
        raw_path = Path(str(row['tc_raw_item_path'] or ''))
        payload = json.loads(raw_path.read_text(encoding='utf-8'))
        key = configuration['post_url'].rsplit('/', 1)[-1]
        with closing(self.connect()) as connection:
            membership = connection.execute(
                'SELECT use_context_json FROM task_contents WHERE task_id=? AND audit_result_id=?',
                (row['job_id'], row['id'])).fetchone()
        if _json(membership['use_context_json'], {}).get('media_source_task_id') not in (None, '', str(row['job_id'])):
            raise ValueError('single-post report cannot use another task media source')
        IngestionStore.validate_task_evidence(str(row['job_id']), 'dy', key, payload)
        result = _json(row['result_json'], {})
        validate_single_post_result(str(row['job_id']), configuration,
            {'audit_result_id': row['id'], 'content_id': row['content_id']},
            {'item': payload['item'], 'comments': payload['comments']}, {**result, **dict(row)})
        def count(value):
            if type(value) is int and value >= 0:
                return value
            if isinstance(value, str) and value.isdigit():
                return int(value)
            return None
        item = payload['item']
        videos = result.get('video_results')
        gaps = result.get('audit_gaps') or []
        def completed_video(video):
            if not isinstance(video, dict) or not isinstance(video.get('transcript'), dict):
                return False
            segments = video.get('segment_reviews')
            if (video['transcript'].get('completion_status') not in {'completed', 'no_speech', 'no_audio_track'}
                    or not isinstance(segments, list) or not segments):
                return False
            for segment in segments:
                if (not isinstance(segment, dict) or not isinstance(segment.get('analysis'), dict)
                        or segment['analysis'].get('audit_status') != 'completed'):
                    return False
                reviews = segment.get('library_reviews')
                if (not isinstance(reviews, list) or not reviews
                        or any(not isinstance(review, dict) or review.get('audit_status') != 'completed' for review in reviews)):
                    return False
            return True
        video_complete = (configuration['collect_media'] and isinstance(videos, list)
            and bool(videos) and not gaps and all(completed_video(video) for video in videos))
        text_comments_complete = (result.get('audit_completion_status') == 'completed' and not gaps
            and all(comment.get('audit_status') == 'completed' for comment in result['comments']))
        # MediaCrawler records this capture's Unix milliseconds. Membership
        # created_at is a naive local DB time and cannot safely be labeled UTC.
        captured_at = ''
        captured_ms = item.get('last_modify_ts')
        if type(captured_ms) is int and captured_ms > 0:
            try:
                _, captured_at = unix_timestamp(captured_ms // 1000)
            except ValueError:
                pass  # Unknown capture time must not be replaced with a guessed one.
        return {'target_url': configuration['post_url'], 'captured_at': captured_at,
            'interactions': {name: count(item.get(field)) for name, field in
                (('like_count', 'liked_count'), ('comment_count', 'comment_count'),
                 ('collect_count', 'collected_count'), ('share_count', 'share_count'))},
            'collected_comment_count': len(payload['comments']),
            'collection_scope': {'collect_comments': configuration['collect_comments'],
                'comment_limit': configuration['max_comments'], 'get_sub_comment': configuration['get_sub_comment'],
                'collect_media': configuration['collect_media']},
            'analysis_scope': {'text_and_comments': text_comments_complete, 'media_requested': configuration['collect_media'],
                'video_audited': video_complete}}

    def collection_recovery(self, task_id: str, source_job_ids=()) -> list[dict[str, Any]]:
        from backend.audit_agent.collection_recovery_reporting import validate_recovery_summary
        summaries = []
        with closing(self.connect()) as connection:
            for job_id in sorted({task_id, *source_job_ids}):
                row = connection.execute("SELECT control FROM jobs WHERE id=?", (job_id,)).fetchone()
                control = json.loads(row["control"] or "{}") if row else {}
                if "collection_recovery" in control:
                    summaries.append(validate_recovery_summary(control["collection_recovery"]))
        return summaries

    def geographic_context(self, row) -> dict[str, Any] | None:
        """Freeze the source Job's delivered selection, independently of risk totals."""
        from backend.audit_agent.geographic_delivery import delivery_basis_from_connection
        source_job_id = str(row["job_id"])
        with closing(self.connect()) as connection:
            job = connection.execute("SELECT control FROM jobs WHERE id=?", (source_job_id,)).fetchone()
            control = json.loads(job["control"] or "{}") if job else {}
            summary = control.get("geographic_selection")
            if summary is None:
                return None
            if not isinstance(summary, dict):
                raise ValueError("invalid geographic coverage")
            bases = delivery_basis_from_connection(connection, source_job_id)
        matches = [basis for basis in bases if basis.get("source_job_id") == source_job_id
                   and basis.get("content_key") == str(row["content_key"])]
        if len(matches) != 1:
            raise ValueError("geographic report requires exactly one delivered selection basis")
        basis = matches[0]
        if basis.get("plan_digest") != summary.get("plan_digest"):
            raise ValueError("geographic report plan binding mismatch")
        public_keys = ("candidate_occurrences", "excluded_occurrences", "ineligible_occurrences",
                       "geographic_pending_or_conflict", "reserved", "collected", "handed_off",
                       "collected_not_delivered", "unfinished_queries", "reasons")
        coverage = {"source_job_id": source_job_id, **{key: summary.get(key) for key in public_keys}}
        # Optional versioned fields stay absent for historical report snapshots.
        if "geographic_strategy" in basis:
            if summary.get("geographic_strategy") != basis["geographic_strategy"]:
                raise ValueError("geographic report strategy binding mismatch")
            coverage["geographic_strategy"] = basis["geographic_strategy"]
            coverage["queries"] = deepcopy(summary["queries"])
        return {"coverage": coverage, "selection_basis": basis}

    def coverage(self, task_id: str) -> dict[str, Any]:
        """Return public, sanitized coverage for completed and failed posts."""
        with closing(self.connect()) as connection:
            job = connection.execute("SELECT control FROM jobs WHERE id=?", (task_id,)).fetchone()
            control = json.loads(job["control"] or "{}") if job else {}
            rows = list(
                connection.execute(
                    """
                    SELECT c.content_key, c.note_id, tc.analyze_status
                    FROM task_contents AS tc
                    JOIN contents AS c ON c.id = tc.content_id
                    WHERE tc.task_id = ?
                    ORDER BY tc.id
                    """,
                    (task_id,),
                )
            )
        failure_records: dict[str, dict[str, Any]] = {}
        failure_dir = self.outputs_dir / task_id / "post_failures"
        if failure_dir.is_dir():
            for path in sorted(failure_dir.glob("*.json")):
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(value, dict):
                    continue
                for identity in (value.get("content_key"), value.get("note_id")):
                    cleaned = str(identity or "").strip()
                    if cleaned:
                        failure_records[cleaned] = value

        excluded: list[dict[str, str]] = []
        keyword_failures_path = self.outputs_dir / task_id / "crawler" / "keyword_failures.json"
        keyword_failures = []
        if keyword_failures_path.exists():
            # Fail closed on a damaged coverage record; do not publish a full-coverage claim.
            records = json.loads(keyword_failures_path.read_text(encoding="utf-8"))
            for keyword, record in records.items():
                keyword_failures.append({
                    "keyword": str(keyword), "content_id": str(record.get("content_id") or ""),
                    "error_code": "crawler_media_download_failed",
                    "reason": "媒体下载失败，本关键词未完成精采",
                })
        for row in rows:
            if str(row["analyze_status"] or "") != "failed":
                continue
            post_id = str(row["note_id"] or row["content_key"] or "").strip()
            record = failure_records.get(str(row["content_key"] or "")) or failure_records.get(post_id) or {}
            error_code = self._public_failure_code(record)
            excluded.append(
                {
                    "post_id": post_id,
                    "note_id": post_id,
                    "analyze_status": "failed",
                    "stage": self._public_failure_stage(record.get("stage")),
                    "reason": self._public_failure_reason(error_code),
                    "error_code": error_code,
                }
            )
        result = {
            "collection_incomplete": control.get("collection_finalized") is True or bool(keyword_failures),
            "skipped_keywords": keyword_failures,
            "candidate_posts": len(rows),
            "selected_posts": sum(
                str(row["analyze_status"] or "") == "completed" for row in rows
            ),
            "excluded_failed_posts": excluded,
        }
        upload = self.upload_configuration(task_id)
        if upload is not None:
            members = {item['content_key']: item for item in self.upload_selection(task_id, upload)}
            failures = {item['post_id']: item for item in excluded}
            materials = []
            for index, asset in enumerate(upload['upload_manifest']['assets']):
                failure = failures.get(asset['id'])
                material = dict(attachment_id=asset['id'], filename=asset['filename'],
                    media_type=asset['media_type'], order=index,
                    status=members[asset['id']]['analyze_status'],
                    reason=failure['reason'] if failure else '', error_code=failure['error_code'] if failure else '')
                materials.append(material)
                if failure is not None:
                    failure.update(filename=asset['filename'], attachment_id=asset['id'], order=index)
            result['uploaded_materials'] = materials
            result['account_applicability'] = result['comment_applicability'] = 'not_applicable'
        return result

    @staticmethod
    def _public_failure_code(record: dict[str, Any]) -> str:
        stored = str(record.get("error_code") or "").strip().lower()
        if stored and all(character.isalnum() or character == "_" for character in stored):
            return stored[:80]
        statuses = [
            int(value)
            for value in record.get("http_statuses") or []
            if isinstance(value, int) or str(value).isdigit()
        ]
        if statuses:
            return f"audit_http_{statuses[-1]}"
        error_types = {
            str(value or "")
            for value in [record.get("error_type"), *(record.get("cause_types") or [])]
        }
        if "FusionAuditContractError" in error_types:
            return "fusion_contract_invalid"
        if error_types.intersection(
            {"QwenTimeoutError", "Timeout", "TimeoutError", "ReadTimeout"}
        ):
            return "audit_timeout"
        return "post_audit_failed"

    @staticmethod
    def _public_failure_stage(value: Any) -> str:
        stage = str(value or "post_audit").strip().lower()
        if not stage or not all(character.isalnum() or character == "_" for character in stage):
            return "post_audit"
        return stage[:80]

    @staticmethod
    def _public_failure_reason(error_code: str) -> str:
        if error_code == "upload_media_not_ready":
            return "上传文件缺失、损坏或未通过完整性校验"
        if error_code == "asr_gpu_out_of_memory":
            return "语音转写 GPU 显存不足，帖子审核未完成"
        if error_code == "audit_content_blocked":
            return "模型供应商内容安全检查拦截，审核未完成，不代表已判定违规"
        if error_code == "audit_provider_unavailable":
            return "审核服务未配置或不可用"
        if error_code == "fusion_contract_invalid":
            return "审核结果未通过证据或格式校验"
        if error_code == "audit_timeout":
            return "审核请求超时，补试结束后仍未完成"
        if error_code.startswith("audit_http_401") or error_code.startswith("audit_http_403"):
            return "审核服务认证失败"
        if error_code.startswith("audit_http_4"):
            return "审核服务未接受本次请求"
        if error_code.startswith("audit_http_5"):
            return "审核服务暂时不可用"
        return "帖子审核未完成"

    def adapt_evidence(self, row: sqlite3.Row):
        context = EvidenceContext(
            audit_result_id=int(row["id"]),
            task_id=str(row["job_id"]),
            content_id=row["content_id"],
            outputs_dir=self.outputs_dir,
            raw_item_path=str(row["tc_raw_item_path"] or ""),
        )
        return EvidenceAdapter().adapt(_json(row["result_json"], {}), context).evidence


def build_immutable_snapshot(
    source: CanonicalReportSource,
    task_id: str = TASK_ID,
) -> ImmutableReportSnapshot:
    with source.frozen_database() as (frozen, digest):
        return _build_immutable_snapshot(frozen, task_id, digest)


def _build_immutable_snapshot(
    source: CanonicalReportSource,
    task_id: str,
    source_digest: str,
) -> ImmutableReportSnapshot:
    rows = source.canonical_rows(task_id)
    if not rows:
        raise ValueError(f"no canonical rows for {task_id}")
    config = source.config(task_id)
    upload_reader = getattr(source, 'upload_configuration', None)
    upload_configuration = upload_reader(task_id) if callable(upload_reader) else None
    posts: list[SnapshotPost] = []
    findings: list[SnapshotFinding] = []
    evidences: list[SnapshotEvidence] = []
    direct_count = 0
    indirect_count = 0
    counter_count = 0
    legacy_image_count = 0
    manual_matches = 0
    geographic_coverage = {}

    for row in rows:
        result = _json(row["result_json"], {})
        author = _json(row["author_json"], {})
        audit_result_id = int(row["id"])
        post_ref = f"post:{row['content_key'] or row['content_id'] or audit_result_id}"
        finding_ref = make_finding_id(audit_result_id)
        canonical_key = str(row["content_key"] or row["content_id"] or audit_result_id)
        raw_item = read_verified_raw_item(
            row["tc_raw_item_path"], expected_aweme_id=canonical_key,
            identity_field="note_id" if upload_configuration is not None else "aweme_id"
        )
        raw_source_title = normalize_source_id(
            (raw_item or {}).get("title") or (raw_item or {}).get("desc")
        )
        stored_source_title = normalize_source_id(row["title"])
        if (
            raw_source_title
            and stored_source_title
            and raw_source_title != stored_source_title
        ):
            raise ValueError(
                "raw and stored source titles disagree for content "
                f"{canonical_key}"
            )
        source_title = raw_source_title or stored_source_title
        audit_title = normalize_source_id(result.get("content_title"))
        if audit_title:
            display_title = audit_title
            display_title_source = "audit_generated"
        elif source_title:
            display_title = source_title
            display_title_source = "source"
        else:
            display_title = ""
            display_title_source = "unavailable"
        _, published_at = unix_timestamp((raw_item or {}).get("create_time"))
        captured_at = utc_timestamp(row["tc_captured_at"])
        analyzed_at = utc_timestamp(row["analyzed_at"])
        raw_comments = result.get("comments") or []
        if not isinstance(raw_comments, list):
            raise TypeError(f"comments are not an array for content {canonical_key}")
        comments: list[dict[str, Any]] = []
        comment_ids: set[str] = set()
        for source_comment in raw_comments:
            if not isinstance(source_comment, dict):
                raise TypeError(
                    f"comment is not an object for content {canonical_key}"
                )
            comment_id = normalize_source_id(source_comment.get("comment_id"))
            if not comment_id or comment_id in comment_ids:
                raise ValueError(
                    f"duplicate or empty Comment identity for content {canonical_key}"
                )
            comment_ids.add(comment_id)
            parent_key = normalize_source_id(source_comment.get("aweme_id"))
            if parent_key and parent_key != canonical_key:
                raise ValueError(
                    f"Comment {comment_id} points to the wrong parent Post"
                )
            _, comment_time = unix_timestamp(source_comment.get("create_time"))
            comment_audit_status = normalize_source_id(
                source_comment.get("audit_status")
            ).lower()
            comment_risk_level = normalize_source_id(
                source_comment.get("risk_level")
            ).lower()
            local_empty = source_comment.get("audit_source") == "local_empty"
            if local_empty:
                comment_audit_status, comment_risk_level = "pending", "unavailable"
            elif not comment_audit_status and not comment_risk_level:
                comment_audit_status = "unavailable"
                comment_risk_level = "unavailable"
            elif comment_audit_status not in {
                "completed",
                "failed",
                "pending",
                "queued",
            }:
                raise ValueError(
                    f"Comment {comment_id} has invalid audit status"
                )
            elif comment_audit_status in {"failed", "pending", "queued"} and comment_risk_level in {
                "", "unknown", "unavailable"
            }:
                # Missing results are not a safe verdict. Preserve the audit
                # status and include the comment in incomplete coverage.
                comment_risk_level = "unavailable"
            elif comment_risk_level not in {"none", "low", "medium", "high"}:
                raise ValueError(
                    f"Comment {comment_id} has invalid risk level"
                )
            comments.append(
                {
                    **({key: source_comment[key] for key in ('media_contract_version', 'findings', 'coverage_summary', 'incomplete_with_confirmed_risk', 'audit_scope') if key in source_comment} if source_comment.get('media_contract_version') else {}),
                    "comment_id": comment_id,
                    "sec_uid": normalize_source_id(source_comment.get("sec_uid")),
                    "nickname": normalize_source_id(source_comment.get("nickname")),
                    "audit_status": comment_audit_status,
                    "risk_level": comment_risk_level,
                    "risk_score": None if local_empty else source_comment.get("risk_score"),
                    "risk_type": normalize_source_id(source_comment.get("risk_type")),
                    "content": normalize_source_text(source_comment.get("content")),
                    "create_time": comment_time,
                }
            )
        comments.sort(key=lambda item: item["comment_id"])
        caption = result.get("desc_zh") or result.get("desc") or ""
        post_payload = {
            "canonical_key": canonical_key,
            "revision": str(row["updated_at"] or row["analyzed_at"] or audit_result_id),
            "platform": str(row["platform"] or ""),
            "source_title": source_title,
            "display_title": display_title,
            "display_title_source": display_title_source,
            "title": display_title,
            "published_at": published_at,
            "captured_at": captured_at,
            "analyzed_at": analyzed_at,
            "caption": caption,
            "url": row["url"] or result.get("url") or "",
            "author": author.get("nickname") or result.get("author", {}).get("nickname", ""),
            "author_display": {"nickname": author.get("nickname", ""), "platform": row["platform"] or ""},
            "source_content": {
                "title": result.get("title") or "",
                "title_zh": result.get("title_zh") or "",
                "desc": result.get("desc") or "",
                "desc_zh": result.get("desc_zh") or "",
                "video_results": result.get("video_results") if isinstance(result.get("video_results"), list) else [],
                **({"image_analyses": result["image_analyses"]} if isinstance(result.get("image_analyses"), list) else {}),
            },
            "raw_content_payload": result,
            "comments": comments,
        }
        if upload_configuration is not None:
            post_payload['upload_attachment'] = deepcopy(raw_item['upload_attachment'])
            post_payload['upload_order'] = raw_item['upload_order']
            post_payload['account_applicability'] = 'not_applicable'
            post_payload['comment_applicability'] = 'not_applicable'
        geographic_reader = getattr(source, "geographic_context", None)
        detail_reader = getattr(source, 'single_post_context', None)
        detail = detail_reader(row) if callable(detail_reader) else None
        if detail is not None:
            post_payload['investigation_evidence'] = detail
            post_payload['captured_at'] = detail['captured_at']
        geographic = geographic_reader(row) if callable(geographic_reader) else None
        if geographic is not None:
            basis = geographic["selection_basis"]
            if (basis.get("source_job_id"), basis.get("content_key")) != (str(row["job_id"]), canonical_key):
                raise ValueError("geographic selection source identity mismatch")
            post_payload["selection_basis"] = basis
            source_job_id = str(row["job_id"])
            coverage_value = geographic["coverage"]
            if source_job_id in geographic_coverage and geographic_coverage[source_job_id] != coverage_value:
                raise ValueError("geographic coverage changed during report freeze")
            geographic_coverage[source_job_id] = coverage_value
        if hasattr(source, "provenance_for_row"):
            post_payload["source_provenance"] = source.provenance_for_row(row)
        posts.append(
            SnapshotPost(post_ref, canonical_key, post_payload["revision"], post_payload, stable_hash(post_payload))
        )
        categories = _json(row["categories_json"], None)
        if not isinstance(categories, list):
            categories = result.get("categories") if isinstance(result.get("categories"), list) else []
        finding_payload = {
            "audit_result_id": audit_result_id,
            "decision": row["decision"] or result.get("decision") or "",
            "risk_level": row["risk_level"] or result.get("risk_level") or "",
            "risk_score": result.get("risk_score"),
            "categories": [str(item) for item in categories],
            "summary": row["summary"] or result.get("summary") or "",
            "risk_basis": result.get("risk_basis") or "",
            "primary_risk": result.get("primary_risk") or "",
            "completed_at": row["analyzed_at"] or "",
            "audit_config_revision_id": row["audit_config_revision_id"] or config["id"],
            "review_status": row["review_status"] or "",
            "review_note": row["review_note"] or "",
            "content_key": canonical_key,
            "content_id": row["content_id"],
            "source_platform": row["platform"] or "",
            "content_url": row["url"] or result.get("url") or "",
            "author": author.get("nickname") or result.get("author", {}).get("nickname", ""),
            "raw_effective_result": result,

        }
        if finding_payload["risk_level"] == "unknown" and finding_payload["decision"] == "review":
            finding_payload.update(blocked_review_fields(result))
        if hasattr(source, "provenance_for_row"):
            finding_payload["source_provenance"] = source.provenance_for_row(row)
        findings.append(
            SnapshotFinding(finding_ref, audit_result_id, post_ref, finding_payload, stable_hash(finding_payload))
        )
        expected = MANUAL_REVIEW_EXPECTED.get(canonical_key)
        if expected and finding_payload["risk_level"] == expected[0] and len(result.get("evidence_items") or []) == expected[1]:
            manual_matches += 1
        for evidence in source.adapt_evidence(row):
            support = evidence.support_type.value
            if support == SupportType.INDIRECT.value:
                indirect_count += 1
            elif support == SupportType.COUNTER_EVIDENCE.value:
                counter_count += 1
            if support != SupportType.DIRECT.value:
                continue
            direct_count += 1
            source_formats = tuple(sorted({item.value for item in evidence.source_formats} | {evidence.source_format.value}))
            if SourceFormat.LEGACY_RISK_IMAGE.value in source_formats:
                legacy_image_count += 1
            evidence_ref = make_evidence_id(audit_result_id, evidence.local_evidence_id)
            payload = {
                "evidence_id": evidence_ref,
                "local_evidence_id": evidence.local_evidence_id,
                "evidence_type": evidence.evidence_type.value,
                "original_text": evidence.original_text,
                "translated_text": evidence.translated_text,
                "timestamp_start": evidence.timestamp_start,
                "timestamp_end": evidence.timestamp_end,
                "summary": evidence.summary,
                "reason": evidence.summary,
                "source_json_path": evidence.source_json_path,
                "asset_path": evidence.asset_path,
                "source_formats": list(source_formats),
                "audit_result_id": audit_result_id,
                "content_id": row["content_id"],
                "support_type": support,
            }
            evidences.append(
                SnapshotEvidence(
                    evidence_ref,
                    audit_result_id,
                    post_ref,
                    finding_ref,
                    support,
                    source_formats,
                    payload,
                    stable_hash(payload),
                )
            )

    decisions: dict[str, int] = {}
    risk_levels: dict[str, int] = {}
    for finding in findings:
        decisions[finding.payload["decision"]] = decisions.get(finding.payload["decision"], 0) + 1
        risk_levels[finding.payload["risk_level"]] = risk_levels.get(finding.payload["risk_level"], 0) + 1
    statistics = {
        "source_db_digest_kind": SQLITE_BACKUP_DIGEST,
        "source_task_identity": {
            "explicit_creator_target": source.has_explicit_creator_target(task_id),
            "creator_account": source.creator_account_identity(task_id),
            **({"media_source": "upload", "upload_manifest": upload_configuration["upload_manifest"]}
               if upload_configuration is not None else {}),
        },
        "canonical_posts": len(posts),
        "findings": len(findings),
        "direct_evidence": len(evidences),
        "direct_legacy_risk_image": legacy_image_count,
        "indirect_evidence": indirect_count,
        "counter_evidence": counter_count,
        "decision": dict(sorted(decisions.items())),
        "risk_level": dict(sorted(risk_levels.items())),
        "manual_corrections": manual_matches,
    }
    recovery_reader = getattr(source, "collection_recovery", None)
    recovery = recovery_reader(task_id, {str(row["job_id"]) for row in rows}) if callable(recovery_reader) else []
    if recovery:
        statistics["collection_recovery"] = recovery
    if geographic_coverage:
        statistics["geographic_coverage"] = [geographic_coverage[key] for key in sorted(geographic_coverage)]
    coverage_source = getattr(source, "coverage", None)
    coverage = coverage_source(task_id) if callable(coverage_source) else coverage_source
    if isinstance(coverage, dict):
        statistics["source_coverage"] = coverage
        statistics["source_configuration"] = config
    relations = [
        {"post_ref": item.post_ref, "finding_ref": item.finding_ref, "evidence_ref": item.ref}
        for item in evidences
    ]
    relation_hash = stable_hash(relations)
    snapshot_body = {
        "task_id": task_id,
        "display_name": source.task_name(task_id),
        "source_db_sha256": source_digest,
        "source_db_digest_kind": SQLITE_BACKUP_DIGEST,
        "source_task_identity_hash": stable_hash(statistics["source_task_identity"]),
        "source_revision": stable_hash([(item.ref, item.revision, item.payload_hash) for item in posts]),
        "audit_config_revision_id": config["id"],
        "posts": [item.payload_hash for item in posts],
        "findings": [item.payload_hash for item in findings],
        "evidence": [item.payload_hash for item in evidences],
        "relations": relation_hash,
    }
    if upload_configuration is not None:
        snapshot_body["source_coverage_hash"] = stable_hash(statistics["source_coverage"])
    if isinstance(coverage, dict):
        snapshot_body["source_configuration_hash"] = stable_hash(config)
    if geographic_coverage:
        snapshot_body["geographic_coverage_hash"] = stable_hash(statistics["geographic_coverage"])
    if recovery:
        snapshot_body["collection_recovery_hash"] = stable_hash(recovery)
    snapshot_hash = stable_hash(snapshot_body)
    return ImmutableReportSnapshot(
        snapshot_ref=f"snapshot-{snapshot_hash[:16]}",
        task_id=task_id,
        display_name=source.task_name(task_id),
        source_db_sha256=snapshot_body["source_db_sha256"],
        source_revision=snapshot_body["source_revision"],
        audit_config_revision_id=config["id"],
        posts=tuple(posts),
        findings=tuple(findings),
        evidence=tuple(evidences),
        relation_hash=relation_hash,
        snapshot_hash=snapshot_hash,
        statistics=statistics,
    )
