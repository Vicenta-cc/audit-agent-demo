from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import random
import re
import shutil
import shlex
import sqlite3
import sys
import threading
import tempfile
import traceback
from contextlib import ExitStack, nullcontext, contextmanager
from functools import wraps
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter, time_ns

import requests
from websockets.exceptions import ConnectionClosed

from .auth_state_cipher import auth_state_cipher
from .asr_chunks import ASROutOfMemoryError, is_asr_oom
from .asset_utils import download_url_with_error, safe_filename_from_url, split_csv_urls
from backend.investigation_creation.errors import InvestigationCreationError
from .collection_wait import RecoveryWaitExhausted
from .analysis_errors import AnalysisPersistenceError, audit_storage_write
from .collection_recovery_runner import RecoveryDeferred
from .crawler_route import CollectionRouteError, get_current_route_context, acquire_route_execution, route_execution_context
from .config import settings
from .crawler_account_store import account_in_slow_mode, crawler_account_store
from .crawler_adapter import (
    IMAGE_EXTENSIONS,
    PLATFORM_DATA_DIRS,
    VIDEO_EXTENSIONS,
    CrawlerAuthenticationError,
    CrawlerCollectionIncompleteError,
    CrawlerMediaDownloadError,
    CrawlOutput,
    CrawlerVerificationError,
    CrawlerRateLimitError,
    MediaCrawlerAdapter,
)
from .account_rotation import AccountRotationManager, risk_cooldown_seconds
from .evidence_groups import build_evidence_groups
from .ingestion import AuditResultStore, BatchWriter, IngestionStore, comment_content_identity, content_identity
from .job_store import job_store
from .job_state import failure_metadata
from .knowledge_packages import get_default_knowledge_package
from .lexicon_store import LexiconStore
from .models import AuditSubject
from .ocr_processor import VideoOCRTracker
from .prompts import get_prompt_set
from .qwen_client import QwenClient, QwenTimeoutError, QwenProviderError, QwenContentBlockedError, is_content_blocked
from .rule_compiler import DEFAULT_THRESHOLDS, compact_library_policy
from .translation import TranslationProcessor
from .triage import (TriageEngine, legacy_collected_keywords, load_collected_selections,
                     mark_candidates_collected, rank_candidates, select_candidate, write_candidates_file)
from .video_processor import DemoAudioProcessor, DemoFrameExtractor



UPLOAD_VIDEO_REVIEW_MODEL = "qwen3.8-max"


class _TriagePreparationStopped(Exception):
    """User control stopped collection before a selected item was delivered."""


@contextmanager
def _tracked_geographic_route_borrow(borrowed, pending):
    released = threading.Event()
    route = borrowed.__enter__()
    pending.append(released)
    try:
        yield route
    finally:
        borrowed.__exit__(None, None, None)
        # A failed release must not signal that the account/exit slot is free.
        released.set()


def _wait_for_geographic_route_borrows(pending, *, stop, fence, analysis_suspended=lambda: False):
    while pending:
        fence()
        if stop():
            raise CollectionRouteError("SUPPLEMENT_DEFERRED")
        if analysis_suspended() and not pending[0].is_set():
            raise CollectionRouteError("SUPPLEMENT_DEFERRED")
        if pending[0].wait(0.1):
            pending.pop(0)


def _geographic_commit(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._geographic_commit_guard():
            return method(self, *args, **kwargs)
    return guarded


class _GeographicFencedStore:
    """Fence short writes without holding the Run lock across model/crawler calls."""
    def __init__(self, store, pipeline, writes):
        self._store = store
        self._pipeline = pipeline
        self._writes = writes

    def __getattr__(self, name):
        value = getattr(self._store, name)
        if name not in self._writes:
            return value
        @wraps(value)
        def guarded(*args, **kwargs):
            with self._pipeline._geographic_commit_guard():
                return value(*args, **kwargs)
        return guarded

_crawler_lock = threading.Lock()
_analysis_locks_guard = threading.Lock()
_analysis_locks: dict[str, threading.RLock] = {}


def _analysis_lock_for(job_id: str) -> threading.RLock:
    with _analysis_locks_guard:
        return _analysis_locks.setdefault(job_id, threading.RLock())


def _geographic_progress_message(report: dict) -> str:
    progress = report.get("progress") if isinstance(report.get("progress"), dict) else {}
    query = str(progress.get("query") or "").strip()
    rank = progress.get("rank")
    if report.get("stage") == "capture_started" and query:
        return f"地域预筛：正在抓取候选「{query}」"
    if report.get("stage") == "risk_started" and query and type(rank) is int:
        return f"地域预筛：正在对「{query}」第 {rank} 条候选进行风险筛选"
    if report.get("stage") == "geo_started" and query and type(rank) is int:
        return f"地域预筛：正在对「{query}」第 {rank} 条候选进行地域判断"
    if report.get("stage") == "before_detail":
        return "地域精选：已选中候选，正在采集详情和下载媒体"
    if report.get("stage") == "after_detail":
        return "地域精选：详情采集完成，正在提交内容审核"
    return ""


def _authorized_crawler_account_ids(job_id: str) -> frozenset[str] | None:
    """Return public accounts plus the task owner's private accounts."""
    if settings.app_auth_mode != "required":
        return None
    job = job_store.get(job_id) or {}
    owner_user_id = str(job.get("owner_user_id") or "").strip()
    if not owner_user_id:
        return frozenset()
    from backend.application_auth.store import AuthStore

    store = AuthStore(
        settings.app_auth_db,
        default_validity_days=settings.app_account_validity_days,
        activation_mode=settings.app_account_activation_mode,
    )
    private_ids = store.owned_crawler_account_ids(owner_user_id)
    public_ids = frozenset(
        str(account["id"])
        for account in crawler_account_store.list()
        if str(account.get("access_scope") or "private") == "public"
    )
    return private_ids | public_ids

AUDIO_URL_EXTENSIONS = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
AUDIO_FILE_SIGNATURES = (
    b"ID3",
    b"\xff\xfb",
    b"\xff\xf3",
    b"\xff\xf2",
    b"\xff\xf1",
    b"\xff\xf9",
)
VIDEO_TEXT_CONTEXT_MAX_CHARS = 1800
VIDEO_VISUAL_CONTEXT_MAX_CHARS = 1000
VIDEO_CANDIDATE_CONTEXT_MAX_ITEMS = 8
VIDEO_CANDIDATE_TEXT_MAX_ITEMS = 3


class FusionAuditTimeoutError(RuntimeError):
    pass


class FusionAuditContractError(RuntimeError):
    def __init__(self, message: str, *, invalid_evidence_ids=()):
        super().__init__(message)
        self.invalid_evidence_ids = list(invalid_evidence_ids)


class AuditProviderCallError(RuntimeError):
    pass


class AudioExtractionError(AuditProviderCallError):
    """ffmpeg/input/output failure before any ASR provider request."""


class AuditProviderUnavailableError(RuntimeError):
    pass


def search_resume_parameters(
    platform: str,
    initial_start_page: int,
    checkpoint_keyword: str,
    checkpoint_page: int,
) -> tuple[int, str, int | None]:
    """Keep Douyin's saved page scoped to its checkpoint keyword."""
    initial_page = int(initial_start_page or 0)
    saved_keyword = str(checkpoint_keyword or "").strip()
    if platform == "dy":
        initial_index = initial_page - 1 if initial_page > 0 else 0
        saved_page = max(initial_index, int(checkpoint_page))
        if saved_keyword:
            return initial_page, saved_keyword, saved_page
        return initial_page, "", None
    saved_page = max(initial_page, int(checkpoint_page))
    return saved_page, "", None


def crawler_start_page(platform: str, configured_start_page: int) -> int:
    """Keep the user-facing page number intact for the crawler CLI."""
    return max(0, int(configured_start_page or 0))


def _severity_rank(severity) -> int:
    return {"high": 3, "medium": 2, "low": 1}.get(str(severity).lower(), 0)


class AuditPipeline:
    def __init__(self, job_id: str):
        from backend.investigation_creation.execution_health import current_health
        self._execution_health = current_health()
        self.job_id = job_id
        self.qwen = QwenClient()
        self.crawler = MediaCrawlerAdapter()
        self.audio = DemoAudioProcessor()
        self.translator = TranslationProcessor()
        self.frames = DemoFrameExtractor()
        self.ocr = VideoOCRTracker(self.translator)
        self.ingestion = IngestionStore()
        self.audit_results = AuditResultStore()
        self.prompt_set = get_prompt_set("soft")
        self.prompt_profile_snapshot: dict = {}
        self.audit_config_revision_id = ""
        self.rule_snapshot: dict = {}
        self.authoritative_m3 = False

    @staticmethod
    def authoritative_provider_validator(configuration: dict) -> None:
        QwenClient.validate_authoritative_configuration(configuration)

    def _verified_m3_snapshot(self):
        validator = getattr(self, "_m3_snapshot_validator", None)
        if callable(validator):
            configuration = validator()
            if configuration is not None:
                self._geographic_entry = bool(configuration.get("geographic_plan"))
            return configuration
        if not self.job_id.startswith("m3-"):
            return None
        # Direct Job resume must pass the same Run/Job/revision boundary as Worker.
        from backend.investigation_creation.store import InvestigationCreationStore
        from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
        run = InvestigationCreationStore().get_run_for_job(self.job_id)
        if run is None:
            raise ValueError("M3 Job has no authoritative frozen Run")
        if run.confirmed_configuration.get("schema_version") not in {"investigation-run-config-v3", "investigation-run-config-v4", "investigation-run-config-v5"}:
            return None
        adapter = AuditPipelineExecutionAdapter()
        configuration = adapter.verify_run_job(run)
        adapter.validate_m3_configuration(
            configuration,
            schema_version=str(run.confirmed_configuration.get("schema_version") or ""),
            job_id=self.job_id,
        )
        self._geographic_entry = bool(configuration.get("geographic_plan"))
        if configuration.get("geographic_plan"):
            token = run.claim_token
            store = InvestigationCreationStore()
            def geographic_lease_fence():
                if not token or not store.owns_claim(run.id, token):
                    from backend.investigation_creation.errors import LeaseLostError
                    raise LeaseLostError("geographic worker lease expired")
            self._geographic_lease_fence = geographic_lease_fence
            from backend.investigation_creation.geographic_runtime import hold_geographic_claim
            self._geographic_lease_guard = lambda: hold_geographic_claim(store, run.id, token)
        return configuration

    def _assert_geographic_lease(self) -> None:
        self._assert_execution_health()
        fence = getattr(self, "_geographic_lease_fence", None)
        if callable(fence):
            fence()

    def _assert_execution_health(self) -> None:
        health = getattr(self, "_execution_health", None)
        if health is not None:
            health.checkpoint()

    def _geographic_commit_guard(self):
        self._assert_execution_health()
        health = getattr(self, "_execution_health", None)
        if health is not None:
            # Capture authority in background-thread connections. The final
            # target DB commit takes the claim lock, after target lock waits.
            from backend.investigation_creation.execution_health import health_context
            return health_context(health)
        guard = getattr(self, "_geographic_lease_guard", None)
        if callable(guard):
            return guard()
        self._assert_geographic_lease()
        return nullcontext()

    def _fenced_job_store(self):
        if not (getattr(self, "_execution_health", None) is not None
                or getattr(self, "_geographic_entry", False)
                or callable(getattr(self, "_geographic_lease_fence", None))
                or callable(getattr(self, "_geographic_lease_guard", None))):
            return job_store
        if not isinstance(self.ingestion, _GeographicFencedStore):
            self.ingestion = _GeographicFencedStore(self.ingestion, self, {
                "claim_content_for_analysis", "mark_content_status",
                "mark_task_content_status", "reset_analyzing_for_task", "ingest_batch",
            })
        return _GeographicFencedStore(job_store, self, {"update", "update_control", "log"})

    def _assert_collection_execution(self, execution=None):
        from backend.task_admission.execution import assert_collection_task, assert_execution
        recovery_enabled = (getattr(self, '_ordinary_recovery_enabled', False)
                            or getattr(self, '_geographic_recovery_enabled', False))
        check = assert_collection_task if recovery_enabled else assert_execution
        identity = execution or getattr(self, '_admission_execution', None)
        runner = getattr(self, '_collection_recovery_runner', None)
        if recovery_enabled and runner is not None:
            # Analysis/control readers share the claim's existing bounded wait.
            # Retry only this closed read, never analysis or a state mutation.
            return runner.retry_check(lambda: check(self.job_id, identity))
        try:
            return check(self.job_id, identity)
        except sqlite3.OperationalError as error:
            # A background read can start before the producer publishes its
            # Runner, then encounter BUSY during that Runner's resource wait.
            runner = getattr(self, '_collection_recovery_runner', None)
            if (not recovery_enabled or runner is None
                    or getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY):
                raise
            return runner.retry_check(lambda: check(self.job_id, identity))

    def run(self, request, crawl_epoch: int | None = None) -> None:
        self._direct_egress_pin = None
        self._collection_recovery_runner = None
        self._collection_recovery_geographic = None
        self._collection_recovery_binding = None
        self._collection_recovery_summary_committed = False
        self._geographic_entry = bool(getattr(request, "geographic_plan", None))
        job_store = self._fenced_job_store()
        from backend.task_admission.execution import current_execution, collection_recovery_protocol
        admission_execution = current_execution()
        self._admission_execution = admission_execution
        self._ordinary_recovery_enabled = False
        self._geographic_recovery_enabled = False
        if (admission_execution and getattr(self, '_execution_health', None) is not None
                and request.platform == 'dy' and request.crawl_mode in {'search', 'detail', 'creator'}):
            from backend.task_admission.execution import assert_collection_task
            admission = assert_collection_task(self.job_id, admission_execution)
            payload = json.loads(admission['payload_json'])
            recovery_protocol = collection_recovery_protocol(payload)
            if recovery_protocol is not None and payload.get('crawl_mode') == request.crawl_mode:
                self._ordinary_recovery_enabled = recovery_protocol == 1 and not self._geographic_entry
                self._geographic_recovery_enabled = recovery_protocol == 2 and self._geographic_entry
        if settings.app_auth_mode == "required":
            self._assert_collection_execution()
        crawl_epoch_is_current = lambda: True
        crawler_account_id = ""
        self._stream_route_error = None
        try:
            # Detail never falls through to the legacy search/account loop.
            # Its admission and durable budget must be enabled by the recovery factory.
            if request.crawl_mode == "detail" and not self._ordinary_recovery_enabled:
                raise RecoveryDeferred("single_post_recovery_not_enabled")
            # Geographic entry must establish the Run fence before its first Job write.
            geographic_entry = bool(getattr(request, "geographic_plan", None))
            verified = self._verified_m3_snapshot() if geographic_entry else None
            if geographic_entry and verified is None:
                raise ValueError("geographic execution requires a verified frozen Run")
            job_snapshot = job_store.get(self.job_id) or {}
            initial_control = dict(job_snapshot.get("control") or {})
            active_crawl_epoch = int(
                initial_control.get("crawl_epoch") or 0
                if crawl_epoch is None
                else crawl_epoch
            )

            def control() -> dict:
                self._assert_geographic_lease()
                result = job_store.control(self.job_id)
                if settings.app_auth_mode == "required":
                    from backend.task_admission.execution import assert_execution
                    from backend.task_admission.store import AdmissionError
                    try:
                        self._assert_collection_execution(admission_execution)
                    except AdmissionError:
                        result.update(crawl_stop_requested=True,analysis_stop_requested=True,stop_all_requested=True)
                return result

            def crawl_epoch_is_current() -> bool:
                return int(control().get("crawl_epoch") or 0) == active_crawl_epoch

            analysis_suspended = bool(
                initial_control.get("analysis_paused")
                or initial_control.get("analysis_stop_requested")
                or str(job_snapshot.get("analysis_status") or "") in {"paused", "stopped"}
            )
            job_store.update(
                self.job_id,
                status="running",
                crawl_status="running" if request.run_crawler else "skipped",
                analysis_status=(
                    str(job_snapshot.get("analysis_status") or "pending")
                    if analysis_suspended
                    or str(job_snapshot.get("analysis_status") or "")
                    in {"running", "pausing"}
                    else "pending"
                ),
            )
            job_store.update_control(self.job_id, failure={})
            job_store.log(self.job_id, "开始任务")
            verified = verified if geographic_entry else self._verified_m3_snapshot()
            self._configure_upload_source(verified, request.crawl_mode)
            if request.crawl_mode == 'detail' and verified is None:
                raise ValueError('single-post execution requires a verified frozen Run')
            if getattr(request, "geographic_plan", None) and verified is None:
                raise ValueError("geographic execution requires a verified frozen Run")
            if verified is not None:
                if verified.get("crawl_mode") == "detail":
                    self.ingestion.bind_task_scope(self.job_id, verified["platform"],
                        verified["post_url"].rsplit("/", 1)[-1])
                if verified.get("run_crawler") and verified.get("platform") == "dy":
                    from .crawler_route import LocalDirectEgressPin, require_direct_investigation_policy
                    require_direct_investigation_policy()
                    self._direct_egress_pin = LocalDirectEgressPin(
                        execution_id=self.job_id, owner_id=str(job_snapshot.get("owner_user_id") or "local-user"))
                from types import SimpleNamespace
                request = SimpleNamespace(**{**verified, "_authoritative_m3_contract": True,
                    "_confirmed_analyze_limit": verified["analyze_limit"]})
                self.audit_config_revision_id = verified["_verified_audit_config_revision_id"]
                self.rule_snapshot = verified["rule_snapshot"]
                self._set_prompt_context(self._prompt_category_from_source(request), verified["prompt_profile_snapshot"])
            else:
                self.audit_config_revision_id = str(job_snapshot.get("current_audit_config_revision_id") or "")
                self.rule_snapshot = self._rule_snapshot_from_source(job_snapshot or request)
                self._set_prompt_context(self._prompt_category_from_source(request), self._prompt_profile_from_source(request))

            self._triage_local_media = bool((job_snapshot.get("control") or {}).get("triage_local_media"))
            if (request.run_crawler and request.platform == "dy" and not geographic_entry
                    and (request.crawl_mode == "detail" or (request.crawl_mode == "search"
                    and (self._ordinary_recovery_enabled or settings.triage_mode in {"select", "compare"})))):
                self._triage_local_media = True
                job_store.update_control(self.job_id, triage_local_media=True)
            collect_media = bool(getattr(request, "collect_media", True))
            self._geographic_collect_media = collect_media
            if not collect_media:
                job_store.log(
                    self.job_id,
                    "图片与视频采集及审核已关闭：仅处理帖子文本和已采集评论",
                    stage="configuration",
                    level="info",
                    reason="任务参数 collect_media=false",
                    retryable=False,
                    action="skip_image_and_video_analysis",
                )

            geographic = bool(getattr(request, "geographic_plan", None))
            configured_total_notes = int(
                getattr(request, "max_total_notes", 0) or 0
            )
            if configured_total_notes > 0:
                crawl_total_notes = configured_total_notes
            elif request.crawl_mode == "creator":
                crawl_total_notes = int(request.max_notes)
            else:
                historical_keyword_count = max(
                    1,
                    len(
                        [
                            term
                            for term in str(request.keyword or "").split(",")
                            if term.strip()
                        ]
                    ),
                )
                crawl_total_notes = int(request.max_notes) * historical_keyword_count

            def analysis_stop_requested() -> bool:
                current = control()
                return bool(current.get("stop_all_requested") or current.get("analysis_stop_requested"))

            crawl_finished = threading.Event()

            def wait_if_analysis_paused() -> bool:
                pause_announced = False
                while True:
                    current = control()
                    if current.get("stop_all_requested") or current.get(
                        "analysis_stop_requested"
                    ):
                        job_store.update(self.job_id, analysis_status="stopped")
                        return False
                    if not current.get("analysis_paused"):
                        return True
                    if not pause_announced:
                        job_store.update(
                            self.job_id,
                            status="analysis_paused",
                            analysis_status="paused",
                        )
                        job_store.log(
                            self.job_id,
                            "分析已在安全边界暂停，采集与入库继续",
                            stage="control",
                        )
                        pause_announced = True
                    # Do not keep an ended crawl alive solely to wait for a
                    # paused analyzer. Persisted queued contents can be resumed.
                    if crawl_finished.is_set():
                        return False
                    threading.Event().wait(0.2)

            confirmed_limit_value = getattr(request, "_confirmed_analyze_limit", None)
            self.authoritative_m3 = (
                getattr(request, "_authoritative_m3_contract", None) is True
            )
            selection_limit = (
                max(0, int(confirmed_limit_value))
                if confirmed_limit_value is not None and getattr(request, "auto_analyze", None) is None
                else None
            )
            if getattr(self, "_upload_manifest", None):
                selection_limit = None
            dy_creator = request.run_crawler and request.platform == "dy" and request.crawl_mode == "creator"
            membership_options = {"complete_only": True} if dy_creator else {}
            selected_memberships: list[dict] = []
            selected_refs: list[dict] = []
            selected_identities: set[str] = set()
            if request.run_crawler:
                source_root = settings.outputs_dir / self.job_id
                crawl_dir = source_root / "crawler"
                job_store.log(self.job_id,
                    "单帖调查：准备采集指定作品，正在申请账号和采集资源"
                    if request.crawl_mode == "detail" else f"等待 MediaCrawler 爬取锁：{request.platform}")
                last_progress = {"done": -1}
                # A resumed task keeps every already-persisted result, regardless
                # of whether it came from an authoritative M3 run or an ordinary
                # Job. This is the durable idempotency boundary for analysis.
                results: list[dict] = list(job_snapshot.get("items") or [])
                analyzed_ids: set[str] = {
                    str(item.get("content_key") or item.get("note_id") or "")
                    for item in results
                    if item.get("content_key") or item.get("note_id")
                }
                analyze_limit = max(0, request.analyze_limit)
                stream_queue: queue.Queue = queue.Queue()
                stream_enqueue_lock = threading.Lock()
                geographic_route_borrows: list[threading.Event] = []
                ordinary_triage = (not geographic and request.platform == "dy"
                    and (request.crawl_mode == "detail" or (dy_creator and self._ordinary_recovery_enabled)
                         or (request.crawl_mode == "search" and (self._ordinary_recovery_enabled
                             or settings.triage_mode in {"select", "compare"}))))
                analysis_errors: list[BaseException] = []
                batch_writer = BatchWriter(
                    job_id=self.job_id,
                    platform=request.platform,
                    keyword=request.keyword if request.crawl_mode == "search" else (request.creator_url or request.creator_id),
                    category=request.lexicon_category if getattr(request, "keyword_source", "keyword") == "lexicon" else "",
                    root=source_root,
                    batch_size=1 if dy_creator or selection_limit is not None else None,
                )
                raw_items_dir = source_root / "raw_items"
                stop_flusher = threading.Event()
                auto_analyze_crawled_content = bool(
                    (True if geographic else settings.auto_analyze_crawled_content)
                    and getattr(request, "auto_analyze", True)
                    and analyze_limit > 0
                )
                if not auto_analyze_crawled_content:
                    analyze_limit = 0
                    selection_limit = None
                    job_store.update(self.job_id, analysis_status="pending")
                    job_store.log(
                        self.job_id,
                        "当前为采集入库模式：内容会入库，审核分析暂不自动执行，可稍后点击继续分析",
                    )
                analysis_media_scope = self._analysis_media_scope()
                if analysis_media_scope == "image_text":
                    job_store.log(self.job_id, "当前分析范围：仅分析图文内容，视频内容只入库不审核")
                stream_items_enabled = (
                    settings.stream_crawl_analysis or selection_limit is not None or geographic or dy_creator
                )
                use_batch_ingestion = dy_creator or selection_limit is not None or (
                    stream_items_enabled and settings.batch_ingestion_enabled
                )
                stream_analysis = (
                    stream_items_enabled
                    and auto_analyze_crawled_content
                )
                if stream_analysis and analyze_limit > 0 and not analysis_suspended:
                    job_store.update(self.job_id, analysis_status="running")
                skip_final_supplement = use_batch_ingestion and auto_analyze_crawled_content
                stream_callback_enabled = use_batch_ingestion or stream_analysis
                if dy_creator or selection_limit is not None:
                    (
                        selected_memberships,
                        selected_refs,
                    ) = self.ingestion.validated_selection_for_task(self.job_id, **membership_options)
                    selected_identities = {
                        str(membership.get("content_key") or "")
                        for membership in selected_memberships
                        if membership.get("content_key")
                    }
                crawler_concurrency = max(
                    1,
                    min(
                        int(request.max_concurrency or 1),
                        max(1, settings.crawler_max_concurrency),
                    ),
                )
                if crawler_concurrency < int(request.max_concurrency or 1):
                    job_store.log(
                        self.job_id,
                        f"采集并发已限速：请求={request.max_concurrency}，实际={crawler_concurrency}",
                    )
                def crawl_stop_requested() -> bool:
                    current = control()
                    return bool(current.get("crawl_stop_requested") or current.get("stop_all_requested"))

                def log_crawl_progress(done: int, total: int) -> None:
                    if done <= 0 or done == last_progress["done"]:
                        return
                    last_progress["done"] = done
                    job_store.log(self.job_id, f"已爬取 {done}/{total} 条")

                creator_target = min(crawl_total_notes, selection_limit) if selection_limit is not None else crawl_total_notes
                if dy_creator:
                    creator_ref = request.creator_url or request.creator_id
                    checkpoint_json = job_snapshot.get("creator_checkpoint") or ""
                    checkpoint = json.loads(checkpoint_json) if checkpoint_json else {}
                    if checkpoint and checkpoint.get("creator") != creator_ref:
                        raise ValueError("主页续抓断点与任务主页不匹配")
                    log_crawl_progress(len(selected_identities), creator_target)

                def persist_creator_checkpoint(cursor: str, exhausted: bool) -> None:
                    self._assert_execution_health()
                    nonlocal checkpoint, checkpoint_json
                    page = {"creator": creator_ref, "cursor": cursor, "exhausted": exhausted}
                    updated = json.dumps(page, ensure_ascii=False)
                    job_store.advance_creator_checkpoint(self.job_id, active_crawl_epoch, checkpoint_json, updated)
                    checkpoint, checkpoint_json = page, updated

                def persist_crawl_checkpoint(keyword: str, page: int) -> None:
                    self._assert_execution_health()
                    # The crawler reports the page it is about to request. Persisting
                    # that boundary lets the same task resume without changing the
                    # frozen configuration or inheriting another task's cursor.
                    job_store.update(
                        self.job_id,
                        crawl_checkpoint_keyword=keyword,
                        crawl_checkpoint_page=page,
                    )

                def refresh_selected_contents() -> None:
                    (
                        refreshed_memberships,
                        refreshed_refs,
                    ) = self.ingestion.validated_selection_for_task(
                        self.job_id, **membership_options
                    )
                    selected_memberships[:] = refreshed_memberships
                    selected_refs[:] = refreshed_refs
                    selected_identities.clear()
                    selected_identities.update(
                        str(membership.get("content_key") or "")
                        for membership in refreshed_memberships
                        if membership.get("content_key")
                    )

                def put_stream_entry(entry) -> None:
                    with stream_enqueue_lock:
                        if analysis_errors and not (settings.crawler_safety_enabled and request.platform == 'dy'
                                and all(isinstance(error, CollectionRouteError) for error in analysis_errors)):
                            return
                        source_items = [entry["item"]] if isinstance(entry, dict) else entry[0]
                        if ordinary_triage:
                            from .geographic_media import TriageMediaReadiness
                            for item in source_items:
                                TriageMediaReadiness.validate_item_binding(
                                    item, self.job_id, request.platform, content_identity(item, request.platform))
                        bundle = None if geographic or ordinary_triage else getattr(self, "_collection_route_context", None)
                        source_item = entry.get("item") if isinstance(entry, dict) else next(iter(entry[0]), {})
                        source = (source_item or {}).get("collection_route_provenance") or {}
                        if bundle is not None and source.get("source_account_id") != bundle.account_id:
                            bundle = None
                        borrowed = bundle.borrow() if bundle is not None else None
                        if borrowed is not None:
                            if geographic:
                                borrowed = _tracked_geographic_route_borrow(borrowed, geographic_route_borrows)
                            bundle = borrowed.__enter__()
                        try:
                            stream_queue.put(("route_entry", entry, bundle, borrowed))
                        except BaseException:
                            if borrowed is not None:
                                borrowed.__exit__(None, None, None)
                            raise

                def enqueue_geographic_refs(refs) -> None:
                    # The geographic delivery ledger has already committed these
                    # exact evidence files and membership in one transaction.
                    refresh_selected_contents()
                    if stream_analysis:
                        for ref in refs:
                            put_stream_entry(ref)

                def prepare_ordinary_comment_media(contents, comments):
                    config = (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config")
                    if request.platform == "dy" and config and bool(getattr(request, "collect_media", True)) and bool(getattr(request, "collect_comments", True)) and not geographic and not ordinary_triage:
                        from .comment_media_delivery import prepare, ordinary_binding, resources
                        from .ordinary_comment_media import required_media_state
                        for media_item in contents:
                            media_comments = [c for c in comments if self._content_id(c, request.platform) == self._content_id(media_item, request.platform)]
                            if not resources(media_comments, self._content_id(media_item, request.platform)):
                                continue
                            policy = self._geographic_media_policy(media_item, request.platform, True)
                            readiness = required_media_state(crawl_dir, media_item, policy)
                            if readiness == "pending":
                                return False
                            media_binding = ordinary_binding(self.job_id, request.platform, media_item)
                            required_ready = readiness == "ready"
                            live_route = getattr(self, "_collection_route_context", None)
                            def media_fence():
                                self._assert_geographic_lease()
                                if crawl_stop_requested():
                                    raise _TriagePreparationStopped("comment media preparation stopped")
                            def media_download(url, target, **budget):
                                job = job_store.get(self.job_id) or {}
                                return download_url_with_error(url, target, platform=request.platform,
                                    referer=self._content_url(media_item, request.platform),
                                    collection_route_provenance=media_item.get("collection_route_provenance"),
                                    owner_id=str(job.get("owner_user_id") or "local-user"), execution_id=self.job_id,
                                    route_context=live_route, required_route=True, **budget)
                            prepare(crawl_dir, media_binding, media_comments, config,
                                owner_id=str((job_store.get(self.job_id) or {}).get("owner_user_id") or "local-user"),
                                download=media_download, fence=media_fence, task_root=source_root, health=getattr(self, "_execution_health", None),
                                route_available=required_ready and live_route is not None and not (getattr(settings, "crawler_proxy_trial_id", "") or os.environ.get("MEDIACRAWLER_PROXY_TRIAL_ID")),
                                deferred_reason="post_required_not_ready" if not required_ready else "route_unavailable")
                    return True

                def enqueue_stream_batch(
                    contents: list[dict], comments: list[dict]
                ) -> bool | None:
                    if dy_creator:
                        for item in contents:
                            if not crawl_epoch_is_current():
                                raise RuntimeError("主页续抓轮次已经结束")
                            key = content_identity(item, "dy")
                            if not key or key in selected_identities or len(selected_identities) >= creator_target:
                                continue
                            if not prepare_ordinary_comment_media([item], comments):
                                return False
                            for path in batch_writer.add([item], comments):
                                ingest_completed_batch(path, creator_key=key)
                        return
                    if selection_limit is not None:
                        refresh_selected_contents()
                        for content in contents:
                            identity = content_identity(content, request.platform)
                            pending_selected = ordinary_triage and any(
                                str(ref.get("content_key")) == identity
                                and ref.get("analyze_status") in {"queued", "failed"}
                                for ref in selected_refs
                            )
                            if (not identity or (not pending_selected and (
                                    identity in selected_identities
                                    or len(selected_memberships) >= selection_limit))):
                                continue
                            if not prepare_ordinary_comment_media([content], comments):
                                return False
                            batch_paths = batch_writer.add([content], comments)
                            if (self._ordinary_recovery_enabled or settings.triage_mode in {"select", "compare"}) and request.crawl_mode == "search":
                                batch_paths.extend(batch_writer.flush_due(force=True))
                            for batch_path in batch_paths:
                                ingest_completed_batch(batch_path)
                            refresh_selected_contents()
                        return
                    if not contents:
                        return
                    if not prepare_ordinary_comment_media(contents, comments):
                        return False
                    if use_batch_ingestion:
                        for batch_path in batch_writer.add(contents, comments):
                            ingest_completed_batch(batch_path)
                        if (self._ordinary_recovery_enabled or settings.triage_mode in {"select", "compare"}) and request.crawl_mode == "search":
                            for batch_path in batch_writer.flush_due(force=True):
                                ingest_completed_batch(batch_path)
                        return
                    if stream_analysis:
                        put_stream_entry((contents, comments))

                def ingest_completed_batch(batch_path: Path, *, creator_key: str = "") -> None:
                    queued = self.ingestion.ingest_batch(batch_path, raw_items_dir)
                    job_store.log(
                        self.job_id,
                        f"ingestion 完成 batch：{batch_path.name}，新内容 {len(queued)} 条",
                    )
                    if creator_key:
                        selected_identities.add(creator_key)
                        log_crawl_progress(len(selected_identities), creator_target)
                    if stream_analysis:
                        for ref in queued:
                            put_stream_entry(ref)

                def flush_route_batches() -> None:
                    if use_batch_ingestion:
                        for batch_path in batch_writer.flush_due(force=True):
                            ingest_completed_batch(batch_path)

                self._route_flush_pending = flush_route_batches

                def flush_batches_periodically() -> None:
                    while not stop_flusher.is_set():
                        for batch_path in batch_writer.flush_due():
                            ingest_completed_batch(batch_path)
                        stop_flusher.wait(1)

                def defer_stream_subject(subject, subject_key, exc):
                    if not settings.crawler_safety_enabled or request.platform != 'dy':
                        raise exc
                    self.ingestion.mark_content_status(request.platform, subject_key, 'queued', task_id=self.job_id)
                    pending = list(control().get('network_deferred_content_ids') or [])
                    if subject_key not in pending:
                        pending.append(subject_key)
                    job_store.update_control(self.job_id, network_deferred_content_ids=pending, collection_partial=True)
                    bundle = getattr(getattr(self, '_media_route_context', None), 'value', None)
                    self._handle_stream_route_error(exc, {'item': {'collection_route_provenance': subject.collection_route_provenance}}, bundle)
                    analysis_errors.append(exc)

                def analyze_stream_ref(ref: dict) -> None:
                    if analyze_limit <= 0:
                        return
                    if analyze_limit and len(results) >= analyze_limit:
                        return
                    if not wait_if_analysis_paused():
                        return
                    content_key = str(ref.get("content_key") or "")
                    subjects = self._build_subjects(
                        request.platform,
                        [ref["item"]],
                        ref.get("comments", []),
                        source_root,
                        include_media=collect_media,
                    )
                    for subject in subjects:
                        subject_key = content_key or content_identity(ref["item"], request.platform) or subject.note_id
                        if not subject_key or subject_key in analyzed_ids:
                            continue
                        if not self._should_analyze_subject(subject):
                            analyzed_ids.add(subject_key)
                            self._mark_subject_skipped(request.platform, subject_key, subject)
                            continue
                        if analyze_limit and len(results) >= analyze_limit:
                            return
                        if not wait_if_analysis_paused():
                            return
                        claim = self.ingestion.claim_content_for_analysis(
                            self.job_id,
                            request.platform,
                            subject_key,
                            analyze_limit=analyze_limit,
                            retry_check=wait_if_analysis_paused,
                        )
                        if claim is False:
                            analyzed_ids.add(subject_key)
                            continue
                        analyzed_ids.add(subject_key)
                        job_store.log(self.job_id, f"边抓边分析：{subject.note_id}")
                        try:
                            self._begin_subject_audit()
                            result = self._analyze_subject(subject)
                            self._assert_authoritative_provider_healthy()
                        except CollectionRouteError as exc:
                            defer_stream_subject(subject, subject_key, exc)
                            continue
                        except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError):
                            raise
                        except Exception as exc:
                            self._record_subject_failure(request.platform, subject_key, subject, exc)
                            analyzed_ids.add(subject.note_id)
                            continue
                        result_path = self._write_result_json(subject.note_id, result)
                        persisted = self._persist_audit_result(
                            platform=request.platform,
                            content_key=subject_key,
                            result=result,
                            result_path=result_path,
                            content_id=ref.get("content_id"),
                        )
                        self.ingestion.mark_content_status(
                            request.platform,
                            subject_key,
                            "completed",
                            str(result_path),
                            task_id=self.job_id,
                            audit_result_id=int((persisted or {}).get("audit_result_id") or (persisted or {}).get("id") or 0) or None,
                        )
                        results.append(persisted or result)
                        job_store.update(self.job_id, items=results)
                        job_store.log(self.job_id, f"边抓边分析完成：{subject.note_id}")

                def analyze_stream_batch(contents: list[dict], comments: list[dict]) -> None:
                    if analyze_limit <= 0:
                        return
                    if analyze_limit and len(results) >= analyze_limit:
                        return
                    if not wait_if_analysis_paused():
                        return
                    subjects = self._build_subjects(
                        request.platform,
                        contents,
                        comments,
                        source_root,
                        include_media=collect_media,
                    )
                    for subject in subjects:
                        if not subject.note_id or subject.note_id in analyzed_ids:
                            continue
                        subject_key = subject.note_id
                        if not self._should_analyze_subject(subject):
                            analyzed_ids.add(subject.note_id)
                            self._mark_subject_skipped(request.platform, subject.note_id, subject)
                            continue
                        if analyze_limit and len(results) >= analyze_limit:
                            return
                        if not wait_if_analysis_paused():
                            return
                        claim = self.ingestion.claim_content_for_analysis(
                            self.job_id,
                            request.platform,
                            subject_key,
                            analyze_limit=analyze_limit,
                            retry_check=wait_if_analysis_paused,
                        )
                        if claim is False:
                            analyzed_ids.add(subject.note_id)
                            continue
                        analyzed_ids.add(subject.note_id)
                        job_store.log(self.job_id, f"边抓边分析：{subject.note_id}")
                        try:
                            self._begin_subject_audit()
                            result = self._analyze_subject(subject)
                            self._assert_authoritative_provider_healthy()
                        except CollectionRouteError as exc:
                            defer_stream_subject(subject, subject_key, exc)
                            continue
                        except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError):
                            raise
                        except Exception as exc:
                            self._record_subject_failure(request.platform, subject_key, subject, exc)
                            analyzed_ids.add(subject.note_id)
                            continue
                        result_path = self._write_result_json(subject.note_id, result)
                        persisted = self._persist_audit_result(
                            platform=request.platform,
                            content_key=subject_key,
                            result=result,
                            result_path=result_path,
                        )
                        self.ingestion.mark_content_status(
                            request.platform,
                            subject_key,
                            "completed",
                            str(result_path),
                            task_id=self.job_id,
                            audit_result_id=int((persisted or {}).get("audit_result_id") or (persisted or {}).get("id") or 0) or None,
                        )
                        results.append(persisted or result)
                        job_store.update(self.job_id, items=results)
                        job_store.log(self.job_id, f"边抓边分析完成：{subject.note_id}")

                def consume_stream_queue() -> None:
                    self._media_route_context = threading.local()
                    try:
                        with _analysis_lock_for(self.job_id):
                            latest_items = (job_store.get(self.job_id) or {}).get("items") or []
                            results[:] = list(latest_items)
                            analyzed_ids.update(
                                str(item.get("content_key") or item.get("note_id") or "")
                                for item in results
                            )
                            while True:
                                current = control()
                                if current.get("analysis_stop_requested") or current.get("analysis_paused") or current.get("stop_all_requested"):
                                    job_store.update(self.job_id, analysis_status=(
                                        "paused" if current.get("analysis_paused") else "stopped"
                                    ))
                                    if crawl_finished.wait(0.1):
                                        return
                                    continue
                                try:
                                    batch = stream_queue.get(timeout=0.1)
                                except queue.Empty:
                                    if crawl_finished.is_set():
                                        return
                                    continue
                                if batch is None:
                                    return
                                _, entry, bundle, borrowed = batch
                                try:
                                    # Thread-local explicitly populated from the queue, never ContextVar inheritance.
                                    self._media_route_context.value = bundle
                                    if isinstance(entry, tuple):
                                        contents, comments = entry
                                        analyze_stream_batch(contents, comments)
                                    else:
                                        analyze_stream_ref(entry)
                                except CollectionRouteError as exc:
                                    self._handle_stream_route_error(exc, entry, bundle)
                                    if not settings.crawler_safety_enabled or request.platform != 'dy':
                                        raise
                                    # Finish local queued subjects, then report the
                                    # route error without resuming network work.
                                    analysis_errors.append(exc)
                                    continue
                                finally:
                                    self._media_route_context.value = None
                                    if borrowed is not None:
                                        borrowed.__exit__(None, None, None)
                    except RecoveryDeferred as exc:
                        # Preserve the recovery reason for the owning thread;
                        # a bounded authority wait is not a permanent user stop.
                        analysis_errors.append(exc)
                    except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError) as exc:
                        # Hand control/storage failures unchanged to the owner after cleanup.
                        analysis_errors.append(exc)
                    except CrawlerVerificationError as exc:
                        analysis_errors.append(exc)
                        job_store.update_control(self.job_id, crawl_stop_requested=True)
                    except CollectionRouteError as exc:
                        analysis_errors.append(exc)
                        job_store.update_control(self.job_id, analysis_stop_requested=True)
                    except Exception as exc:
                        analysis_errors.append(exc)
                        from backend.investigation_creation.errors import LeaseLostError
                        try:
                            self._assert_geographic_lease()
                        except LeaseLostError:
                            return
                        job_store.update_control(self.job_id, analysis_stop_requested=True)
                        job_store.log(
                            self.job_id,
                            f"审核线程异常：{type(exc).__name__}；仅停止审核，采集继续",
                            level="error",
                            reason="审核线程发生不可恢复异常",
                            error_code="analysis_thread_failed",
                            retryable=False,
                            action="stop_analysis_only",
                        )

                    finally:
                        with stream_enqueue_lock:
                            while True:
                                try:
                                    pending = stream_queue.get_nowait()
                                except queue.Empty:
                                    break
                                if pending is not None:
                                    pending_borrow = pending[3]
                                    if pending_borrow is not None:
                                        pending_borrow.__exit__(None, None, None)

                stream_analyzer = None
                batch_flusher = None
                if stream_analysis:
                    stream_analyzer = threading.Thread(
                        target=consume_stream_queue,
                        name=f"audit-stream-analyzer-{self.job_id}",
                        daemon=True,
                    )
                    stream_analyzer.start()
                if dy_creator and stream_analysis:
                    for ref in selected_refs:
                        if ref["analyze_status"] == "queued":
                            put_stream_entry(ref)
                # Each selected detail is flushed by its producer after route close.
                if use_batch_ingestion and selection_limit is None and not dy_creator and not ordinary_triage:
                    batch_flusher = threading.Thread(
                        target=flush_batches_periodically,
                        name=f"audit-batch-flusher-{self.job_id}",
                        daemon=True,
                    )
                    batch_flusher.start()

                crawl_returned = False
                try:
                    def collect_from_accounts():
                        nonlocal crawler_account_id
                        from backend.task_admission.resources import account_lease, selected_account
                        execution_account = control().get("execution_account") or {}
                        preferred_account_id = str(
                            selected_account()
                            or execution_account.get("id")
                            or getattr(request, "crawler_account_id", "")
                            or ""
                        ).strip()
                        def run_geographic_collection(accounts, route_operation, recovery_runner=None):
                            from .geographic_pipeline import GeographicPipeline
                            from .geographic_status import classify_geographic_status
                            if request.crawl_mode != 'search' or request.platform != 'dy':
                                raise ValueError('unsupported geographic runtime path')
                            lease = getattr(self, '_geographic_lease_fence', None)
                            if not callable(lease):
                                raise ValueError('geographic worker lease required')

                            def fence(db):
                                lease()
                                row = db.execute('SELECT control FROM jobs WHERE id=?', (self.job_id,)).fetchone()
                                if row is None or int(json.loads(row[0] or '{}').get('crawl_epoch') or 0) != active_crawl_epoch:
                                    raise ValueError('geographic crawl lease expired')
                                if settings.app_auth_mode == 'required':
                                    self._assert_collection_execution(admission_execution)

                            def publish_geographic_progress(report):
                                job_store.update_control(self.job_id, geographic_selection=report)
                                if message := _geographic_progress_message(report):
                                    job_store.log(self.job_id, message, stage='crawl')

                            options = {'recovery_runner': recovery_runner} if recovery_runner is not None else {}
                            geographic_runner = GeographicPipeline(plan=request.geographic_plan,
                                binding=request._verified_geographic_binding,
                                crawler=self.crawler, ingestion=self.ingestion,
                                state_path=job_store.db_path, save_root=crawl_dir,
                                risk_client=self.qwen, geo_client=self.qwen, accounts=accounts,
                                lease_fence=fence, stop=crawl_stop_requested,
                                on_delivery=enqueue_geographic_refs, retire=self._retire_rotation_account,
                                progress_callback=log_crawl_progress,
                                on_progress=publish_geographic_progress,
                                route_operation=route_operation, state_lock=job_store._lock,
                                prepare_delivery=self._prepare_geographic_delivery, **options)
                            summary = None
                            try:
                                summary, result = geographic_runner.run()
                                return result
                            finally:
                                geographic_runner.fence()
                                if recovery_runner is not None:
                                    self._collection_recovery_geographic = geographic_runner.execution.snapshot()
                                summary = summary if summary is not None else geographic_runner.execution.report()
                                job_store.update_control(self.job_id, geographic_selection=summary,
                                    geographic_incomplete=classify_geographic_status(summary)['status'] == 'incomplete')

                        def wait_geographic_borrowers():
                            def check_wait_fence():
                                self._assert_geographic_lease()
                                if analysis_errors:
                                    raise analysis_errors[0]

                            def analysis_suspended_now():
                                current = control()
                                return bool(current.get('analysis_paused') or current.get('analysis_stop_requested'))

                            _wait_for_geographic_route_borrows(geographic_route_borrows,
                                stop=crawl_stop_requested, fence=check_wait_fence,
                                analysis_suspended=analysis_suspended_now)

                        if (getattr(self, '_ordinary_recovery_enabled', False)
                                or getattr(self, '_geographic_recovery_enabled', False)):
                            recovery_accounts = getattr(self.crawler, 'account_store', None) or crawler_account_store

                            def recovery_check():
                                self._assert_geographic_lease()
                                self._assert_collection_execution(admission_execution)
                                if crawl_stop_requested():
                                    raise CollectionRouteError('SUPPLEMENT_DEFERRED')

                            def recovery_account(claimed):
                                nonlocal crawler_account_id
                                crawler_account_id = claimed.account['id']
                                job_store.update_control(self.job_id, execution_account={
                                    'id': crawler_account_id,
                                    'display_name': claimed.account.get('display_name') or crawler_account_id})
                                recovery_accounts.mark_used(crawler_account_id)

                            def recovery_verification(claimed):
                                AccountRotationManager(recovery_accounts, auth_state_cipher).cool_down_after_risk(
                                    claimed.account['id'], require_verification=True)
                                job_store.log(self.job_id,
                                    f"实际采集账号 {claimed.account['id']} 触发平台验证，隔离该账号并保留进度申请其他授权账号",
                                    stage='crawl')

                            if self._geographic_recovery_enabled:
                                from .geographic_collection_recovery import create_geographic_recovery
                                runner = create_geographic_recovery(self, request, crawl_dir,
                                    binding=request._verified_geographic_binding,
                                    preferred_id=preferred_account_id, check=recovery_check,
                                    on_account=recovery_account, on_verification=recovery_verification)
                                self._collection_recovery_runner = runner
                                self._collection_recovery_binding = dict(request._verified_geographic_binding)
                                runner.reconcile()
                                original_route_factory = runner.route_factory

                                @contextmanager
                                def recovery_geographic_route(selected_id):
                                    wait_geographic_borrowers()
                                    with original_route_factory(selected_id) as route:
                                        yield route

                                runner.route_factory = recovery_geographic_route
                                return run_geographic_collection([], recovery_geographic_route, runner)

                            from .ordinary_collection_recovery import create_ordinary_recovery
                            runner, progress, contract = create_ordinary_recovery(
                                self, request, crawl_dir, start_page=int(getattr(request, 'start_page', 0) or 0),
                                max_total_notes=crawl_total_notes, crawler_concurrency=crawler_concurrency,
                                preferred_id=preferred_account_id, check=recovery_check,
                                on_account=recovery_account, on_verification=recovery_verification)
                            self._collection_recovery_runner = runner
                            runner.reconcile()
                            if request.crawl_mode == "creator":
                                return self._run_creator_with_recovery(
                                    save_root=crawl_dir, recovery_runner=runner, recovery_contract=contract,
                                    committed_ids=selected_identities, checkpoint=checkpoint,
                                    target=creator_target, commit_page=persist_creator_checkpoint,
                                    content_callback=enqueue_stream_batch, refresh_committed=refresh_selected_contents,
                                    stop_checker=crawl_stop_requested)
                            if request.crawl_mode == "detail":
                                return self._run_single_post(request=request, save_root=crawl_dir,
                                    recovery_runner=runner, recovery_contract=contract,
                                    stop_checker=crawl_stop_requested, started_callback=None,
                                    progress_callback=log_crawl_progress)
                            output = self._run_triaged_search(
                                request=request, save_root=crawl_dir, start_page=contract['start_page'],
                                max_total_notes=contract['max_total_notes'],
                                crawler_concurrency=contract['crawler_concurrency'],
                                account_auth_state=None, crawler_account_id='',
                                content_callback=enqueue_stream_batch if stream_callback_enabled else None,
                                stream_items=stream_callback_enabled, stop_checker=crawl_stop_requested,
                                started_callback=None, progress_callback=log_crawl_progress,
                                recovery_runner=runner, recovery_progress=progress, recovery_contract=contract)
                            job_store.update_control(self.job_id,
                                no_suspicious_content=bool(getattr(self, 'triage_found_nothing', False)))
                            return output
                        authorized_account_ids = _authorized_crawler_account_ids(self.job_id)
                        safety_ids = authorized_account_ids if authorized_account_ids is not None else {
                            item['id'] for item in crawler_account_store.list(platform=request.platform)
                        }
                        safety_owner = str((job_store.get(self.job_id) or {}).get('owner_user_id') or 'local-user')
                        safety_manager = AccountRotationManager(crawler_account_store, auth_state_cipher)
                        safety_manager.refresh_authorized(request.platform, safety_owner, safety_ids)
                        safety_manager.recover_authorized(request.platform, safety_owner, safety_ids)
                        safety_manager.prepare_exhausted_pool(request.platform, safety_owner, safety_ids)
                        candidates = crawler_account_store.available_accounts(request.platform)
                        if authorized_account_ids is not None:
                            candidates = [
                                item
                                for item in candidates
                                if str(item.get("id") or "")
                                in authorized_account_ids
                            ]
                        candidates.sort(
                            key=lambda item: (bool(selected_account()) and str(item.get('id')) != selected_account(), item.get('access_scope') != 'public', *crawler_account_store.fair_key(item)) if settings.crawler_safety_enabled and request.platform == 'dy' else (str(item.get('id')) != preferred_account_id,)
                        )
                        if str(getattr(settings, "crawler_proxy_trial_id", "") or os.environ.get("MEDIACRAWLER_PROXY_TRIAL_ID", "")).strip():
                            if not preferred_account_id:
                                raise CollectionRouteError("PROXY_CONFIG_INVALID")
                            candidates = [item for item in candidates if item["id"] == preferred_account_id]
                        if preferred_account_id:
                            configured = crawler_account_store.get(preferred_account_id)
                            if configured and configured["platform"] != request.platform:
                                raise RuntimeError("所选采集账号与任务平台不匹配")
                        # Historical non-account Jobs remain readable. Account-backed
                        # Jobs must use the current eligible pool, not a stale identity.
                        if not candidates and preferred_account_id:
                            configured = crawler_account_store.get(preferred_account_id)
                            if configured and configured.get("failure_kind") == "verify":
                                raise RuntimeError(
                                    "crawler_account_verification_required: 当前没有结束冷却的可用账号。"
                                )
                            if (settings.crawler_safety_enabled and request.platform == "dy"
                                    and preferred_account_id in safety_ids and configured
                                    and configured.get("status") == "active"):
                                if configured.get("route_state") == "transport_blocked":
                                    raise RuntimeError("ACCOUNT_ROUTE_BLOCKED：采集出口不可用，请在采集账号页检查原账号的出口。")
                                if configured.get("route_state") == "manual_required":
                                    raise RuntimeError("ACCOUNT_MANUAL_REQUIRED：采集账号需人工处理，请在采集账号页查看记录并核验。")
                            raise CrawlerAuthenticationError("当前没有可用采集账号，请重新登录")
                        if not candidates and settings.app_auth_mode == "required":
                            raise CrawlerAuthenticationError(
                                "当前没有已授权且可用的采集账号，请联系管理员"
                            )
                        if not candidates:
                            candidates = [None]

                        crawler_account_id = ""
                        account = None
                        account_auth_state = None
                        last_account_error: Exception | None = None
                        empty_recheck_used = False

                        def mark_crawler_started() -> None:
                            if crawler_account_id:
                                crawler_account_store.mark_used(crawler_account_id)

                        def record_execution_account() -> None:
                            # Runtime identity is separate from the confirmed M3
                            # payload. Keep legacy Job fields for existing callers.
                            if not crawler_account_id or not account:
                                return
                            if admission_execution is not None:
                                admission_store, admission_task, admission_token = admission_execution
                                with admission_store.connect() as db:
                                    db.execute("UPDATE task_admissions SET resource_account_id=? WHERE task_id=? AND execution_token=? AND state='RESERVED'", (crawler_account_id, admission_task, admission_token))
                            identity = {"id": crawler_account_id,
                                        "display_name": str(account.get("display_name") or crawler_account_id)}
                            job_store.update_control(self.job_id, execution_account=identity)
                            if not self.authoritative_m3:
                                job_store.update(self.job_id, crawler_account_id=identity["id"],
                                                 crawler_account_display_name=identity["display_name"])

                        def latest_resume_parameters():
                            latest = job_store.get(self.job_id) or {}
                            initial_page = crawler_start_page(
                                request.platform, int(request.start_page or 0)
                            )
                            checkpoint_keyword = str(
                                latest.get("crawl_checkpoint_keyword") or ""
                            )
                            checkpoint_page = latest.get("crawl_checkpoint_page")
                            if not checkpoint_keyword or checkpoint_page is None:
                                checkpoint_page = initial_page
                            return search_resume_parameters(
                                request.platform,
                                initial_page,
                                checkpoint_keyword,
                                int(checkpoint_page),
                            )

                        skip_content_ids_file = (
                            Path(str(request.skip_content_ids_file))
                            if getattr(request, "skip_content_ids_file", "") else None
                        )
                        def run_with_current_account(save_root: Path):
                            self._collection_route_context = get_current_route_context()
                            if geographic:
                                with ExitStack() as rotation_leases:
                                    rotation = self._triage_account_rotation(
                                        request.platform, account, account_auth_state, rotation_leases)

                                    @contextmanager
                                    def geographic_route_operation(selected_id):
                                        wait_geographic_borrowers()
                                        with self._geographic_route_operation(request.platform, selected_id,
                                                {item['id'] for item in rotation}) as route:
                                            yield route

                                    return run_geographic_collection(rotation, geographic_route_operation)
                            if request.crawl_mode == "creator":
                                creator_ref = request.creator_url or request.creator_id
                                job_store.log(self.job_id, f"启动 MediaCrawler 博主主页爬取 {request.platform}: {creator_ref}")
                                resume_options = {}
                                remaining = crawl_total_notes
                                if dy_creator:
                                    remaining = creator_target - len(selected_identities)
                                    if remaining <= 0 or checkpoint.get("exhausted"):
                                        return CrawlOutput(request.platform, [], [], save_root)
                                    resume_options = dict(committed_ids=selected_identities,
                                                          resume_cursor=checkpoint.get("cursor", ""),
                                                          commit_page=persist_creator_checkpoint)
                                return self.crawler.run_creator(
                                    platform=request.platform,
                                    creator_id=creator_ref,
                                    max_notes=remaining,
                                    max_comments=request.max_comments,
                                    max_concurrency=crawler_concurrency,
                                    max_items_per_minute=int(getattr(request, "max_items_per_minute", 5) or 5),
                                    get_sub_comment=request.get_sub_comment,
                                    collect_comments=bool(getattr(request, "collect_comments", True)),
                                    collect_media=bool(getattr(request, "collect_media", True)),
                                    save_root=save_root,
                                    progress_callback=None if dy_creator else log_crawl_progress,
                                    content_callback=enqueue_stream_batch if stream_callback_enabled else None,
                                    stream_items=stream_callback_enabled,
                                    stop_checker=crawl_stop_requested,
                                    auth_state=account_auth_state,
                                    account_id=crawler_account_id,
                                    route_context=getattr(self, "_collection_route_context", None),
                                    started_callback=mark_crawler_started,
                                    **resume_options,
                                )
                            if (
                                request.crawl_mode == "search"
                                and str(getattr(settings, "triage_mode", "off") or "off") in {"select", "compare"}
                            ):
                                crawler_start_page, _resume_keyword, _resume_page = latest_resume_parameters()
                                job_store.log(self.job_id, f"启动逐词十选一采集 {request.platform}: {request.keyword}")
                                # 额外账号的租约只在本轮逐词采集期间持有
                                with ExitStack() as rotation_leases:
                                    rotation = self._triage_account_rotation(
                                        request.platform, account, account_auth_state, rotation_leases
                                    )
                                    triaged_output = self._run_triaged_search(
                                        request=request, save_root=save_root, start_page=crawler_start_page,
                                        max_total_notes=crawl_total_notes,
                                        crawler_concurrency=crawler_concurrency, account_auth_state=account_auth_state,
                                        crawler_account_id=crawler_account_id, rotation=rotation,
                                        content_callback=enqueue_stream_batch if stream_callback_enabled else None,
                                        stream_items=stream_callback_enabled, stop_checker=crawl_stop_requested,
                                        started_callback=mark_crawler_started, progress_callback=log_crawl_progress,
                                    )
                                    job_store.update_control(
                                        self.job_id, no_suspicious_content=bool(getattr(self, "triage_found_nothing", False))
                                    )
                                    return triaged_output
                            if getattr(request, "keyword_source", "keyword") == "lexicon":
                                job_store.log(
                                    self.job_id,
                                    f"词库展开 {len(getattr(request, 'lexicon_keywords', []) or [])} 个关键词：{request.lexicon_category}",
                                )
                            job_store.log(self.job_id, f"启动 MediaCrawler 关键词爬取 {request.platform}: {request.keyword}")
                            crawler_start_page, crawler_resume_keyword, crawler_resume_page = latest_resume_parameters()
                            search_output = self.crawler.run_search(
                                platform=request.platform,
                                keyword=request.keyword,
                                start_page=crawler_start_page,
                                max_notes=request.max_notes,
                                max_total_notes=crawl_total_notes,
                                max_comments=request.max_comments,
                                max_concurrency=crawler_concurrency,
                                max_items_per_minute=int(getattr(request, "max_items_per_minute", 5) or 5),
                                search_sort=str(getattr(request, "search_sort", "general") or "general"),
                                get_sub_comment=request.get_sub_comment,
                                collect_comments=bool(getattr(request, "collect_comments", True)),
                                collect_media=bool(getattr(request, "collect_media", True)),
                                save_root=save_root,
                                progress_callback=log_crawl_progress,
                                content_callback=enqueue_stream_batch if stream_callback_enabled else None,
                                stream_items=stream_callback_enabled,
                                stop_checker=crawl_stop_requested,
                                auth_state=account_auth_state,
                                account_id=crawler_account_id,
                                route_context=getattr(self, "_collection_route_context", None),
                                started_callback=mark_crawler_started,
                                checkpoint_callback=persist_crawl_checkpoint,
                                skip_content_ids_file=skip_content_ids_file,
                                reusable_content_db=self.ingestion.db_path if request.platform == "dy" else None,
                                current_task_id=self.job_id,
                                resume_keyword=crawler_resume_keyword,
                                resume_page=crawler_resume_page,
                            )
                            if not stream_callback_enabled:
                                # Preparation stays in the active route without
                                # changing non-streaming ingestion or analysis.
                                prepare_ordinary_comment_media(search_output.contents, search_output.comments)
                            return search_output

                        output = None
                        risk_proxy_ids = set()
                        for candidate_index, candidate in enumerate(candidates):
                            if crawl_stop_requested():
                                break
                            account = candidate
                            if (candidate or {}).get("proxy_id") in risk_proxy_ids:
                                continue
                            crawler_account_id = str((candidate or {}).get("id") or "")
                            with account_lease(request.platform, crawler_account_id) as account_acquired:
                                if not account_acquired:
                                    continue
                                if crawler_account_id and crawler_account_id not in {
                                    item["id"] for item in crawler_account_store.available_accounts(request.platform)
                                }:
                                    # Another task may have cooled or expired this
                                    # account since our candidate snapshot.
                                    continue
                                # Selection and use share the lease with login and
                                # maintenance; grants are checked again at execution.
                                allowed = _authorized_crawler_account_ids(self.job_id)
                                if allowed is not None and crawler_account_id not in allowed:
                                    continue
                                if crawler_account_id:
                                    try:
                                        account_auth_state = auth_state_cipher.decrypt(
                                            crawler_account_store.get_auth_state_ciphertext(crawler_account_id)
                                        )
                                    except Exception as exc:
                                        crawler_account_store.mark_expired(crawler_account_id, str(exc))
                                        last_account_error = CrawlerAuthenticationError("登录态无法读取，请重新登录")
                                        job_store.log(self.job_id, "采集账号登录态无法读取，继续尝试账号池中的下一账号")
                                        continue
                                    if selected_account() != crawler_account_id:
                                        crawler_account_store.record_fair_selection(crawler_account_id, [item['id'] for item in candidates if item])
                                    record_execution_account()
                                    if not self.authoritative_m3:
                                        job_store.log(
                                            self.job_id,
                                            f"执行账号：{account.get('display_name') or crawler_account_id}",
                                        )
                                    self._log_slow_mode(account)
                                else:
                                    account_auth_state = None

                                save_root = (
                                    crawl_dir
                                    if candidate_index == 0
                                    else crawl_dir / f"rotation-{crawler_account_id or candidate_index}"
                                )
                                try:
                                    if geographic or (request.crawl_mode == "search" and str(getattr(settings, "triage_mode", "off") or "off") in {"select", "compare"}):
                                        candidate_output = run_with_current_account(save_root)
                                    else:
                                        with self._route_operation(crawler_account_id):
                                            candidate_output = run_with_current_account(save_root)
                                except CollectionRouteError as exc:
                                    if geographic:
                                        raise
                                    if exc.code not in {'PROXY_EXPIRED','PROXY_TRANSPORT_FAILED','PROXY_CONNECTION_REFUSED','PROXY_AUTH_FAILED'}:
                                        raise
                                    last_account_error = exc
                                    if crawler_account_id:
                                        crawler_account_store.set_route_state(crawler_account_id,state='transport_blocked',pause_reason='')
                                    continue
                                except CrawlerVerificationError as exc:
                                    if (candidate or {}).get("proxy_id"):
                                        risk_proxy_ids.add(candidate["proxy_id"])
                                    if getattr(exc, "triage_rotation_stop", False):
                                        raise
                                    last_account_error = exc
                                    if crawler_account_id and not getattr(exc, "account_risk_recorded", False):
                                        AccountRotationManager(crawler_account_store, auth_state_cipher).cool_down_after_risk(
                                            crawler_account_id
                                        )
                                        exc.account_risk_recorded = True
                                    if request.platform == "dy":
                                        if getattr(self._stream_route_error, 'code', None) == 'PROXY_UNAVAILABLE':
                                            raise
                                        break
                                    remaining = len(candidates) - candidate_index - 1
                                    job_store.log(
                                        self.job_id,
                                        "账号触发平台验证，已进入冷却；"
                                        + (f"继续尝试剩余 {remaining} 个可用账号" if remaining else "本轮账号池已耗尽"),
                                    )
                                    continue
                                except CrawlerAuthenticationError as exc:
                                    if getattr(exc, "triage_rotation_stop", False):
                                        raise
                                    last_account_error = exc
                                    if crawler_account_id and not getattr(exc, "account_risk_recorded", False):
                                        crawler_account_store.mark_expired(crawler_account_id, str(exc))
                                        exc.account_risk_recorded = True
                                    remaining = len(candidates) - candidate_index - 1
                                    job_store.log(
                                        self.job_id,
                                        "账号登录态已失效；"
                                        + (f"继续尝试剩余 {remaining} 个可用账号" if remaining else "本轮账号池已耗尽"),
                                    )
                                    continue

                                if (
                                    request.crawl_mode == "search"
                                    and not geographic
                                    and str(getattr(settings, "triage_mode", "off") or "off") not in {"select", "compare"}
                                    and not candidate_output.contents
                                    and crawler_account_id
                                    and not crawl_stop_requested()
                                    and not empty_recheck_used
                                    and candidate_index + 1 < len(candidates)
                                ):
                                    empty_recheck_used = True
                                    AccountRotationManager(crawler_account_store, auth_state_cipher).cool_down(
                                        crawler_account_id, reason="empty_search", cooldown_seconds=300
                                    )
                                    job_store.log(self.job_id, "搜索结果为空，使用账号池中的下一账号复核")
                                    continue
                                if (
                                    crawler_account_id
                                    and not geographic
                                    and not crawl_stop_requested()
                                    and not (
                                        request.crawl_mode == "search"
                                        and str(getattr(settings, "triage_mode", "off") or "off") in {"select", "compare"}
                                    )
                                    and (crawler_account_store.get(crawler_account_id) or {}).get("risk_count")
                                ):
                                    # 逐词采集在轮换内按账号清零；这里只处理单账号路径
                                    if request.platform != 'dy' or not settings.crawler_safety_enabled:
                                        crawler_account_store.reset_risk(crawler_account_id)
                                output = candidate_output
                                break

                        if output is None and not crawl_stop_requested() and isinstance(last_account_error, CollectionRouteError):
                            degraded = safety_manager.prepare_exhausted_pool(request.platform, safety_owner, safety_ids)
                            if degraded is not None:
                                account = degraded
                                crawler_account_id = degraded['id']
                                with account_lease(request.platform, crawler_account_id) as acquired:
                                    if acquired:
                                        account_auth_state = auth_state_cipher.decrypt(crawler_account_store.get_auth_state_ciphertext(crawler_account_id))
                                        record_execution_account()
                                        # New storage subtree preserves old media provenance.
                                        with self._route_operation(crawler_account_id):
                                            output = run_with_current_account(crawl_dir / 'direct-recollection')

                        if output is None:
                            if crawl_stop_requested():
                                # A user stop wins a race with an account error. The
                                # same Job/checkpoint remains resumable and must not
                                # be rewritten as FAILED merely because no adapter
                                # result was returned before the safe stop boundary.
                                output = CrawlOutput(
                                    platform=request.platform,
                                    contents=[],
                                    comments=[],
                                    output_dir=crawl_dir,
                                )
                            elif last_account_error is not None:
                                raise last_account_error
                            else:
                                raise RuntimeError("crawler_account_login_required: 当前没有可用采集账号。")
                        return output

                    if (dy_creator and not self._ordinary_recovery_enabled
                            and (len(selected_identities) >= creator_target or checkpoint.get("exhausted"))):
                        output = CrawlOutput(request.platform, [], [], crawl_dir)
                    else:
                        with (_crawler_lock if settings.app_auth_mode != "required" else nullcontext()):
                            output = collect_from_accounts()
                    if request.crawl_mode == "detail":
                        enqueue_stream_batch(output.contents, output.comments)
                    if dy_creator:
                        enqueue_stream_batch(output.contents, output.comments)
                        if checkpoint.get("exhausted") and len(selected_identities) < creator_target:
                            job_store.log(self.job_id, f"主页已读完，已采集 {len(selected_identities)}/{creator_target} 条")
                    crawl_returned = True
                finally:
                    if batch_flusher:
                        stop_flusher.set()
                        batch_flusher.join()
                    if use_batch_ingestion:
                        for batch_path in batch_writer.flush_due(force=True):
                            ingest_completed_batch(batch_path)
                    if crawl_returned and crawl_epoch_is_current():
                        crawl_was_stopped = crawl_stop_requested() or (geographic and bool(control().get("geographic_incomplete")))
                        job_store.update(
                            self.job_id,
                            status="crawl_paused" if crawl_was_stopped else "analysis_running",
                            crawl_status="stopped" if crawl_was_stopped else "completed",
                        )
                        job_store.log(
                            self.job_id,
                            "采集已停止，后台继续处理已入库内容"
                            if crawl_was_stopped
                            else "采集已完成，后台继续处理已入库内容",
                            stage="control",
                        )
                    if stream_analyzer:
                        crawl_finished.set()
                        stream_queue.put(None)
                        stream_analyzer.join()
                for analysis_error in analysis_errors:
                    if isinstance(analysis_error, (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError)):
                        raise analysis_error
                for analysis_error in analysis_errors:
                    if isinstance(analysis_error, (CrawlerVerificationError, CollectionRouteError)):
                        raise analysis_error
                if analysis_errors:
                    job_store.update_control(self.job_id, analysis_stop_requested=True)
                    job_store.log(self.job_id, "审核线程已停止，采集已独立完成；待审核内容保留")
                if output.command:
                    job_store.log(self.job_id, f"MediaCrawler command: {shlex.join(map(str, output.command))}")
                if crawl_stop_requested():
                    job_store.log(self.job_id, "采集已暂停，不再抓取新内容")
            elif getattr(self, "_upload_manifest", None):
                source_root = settings.outputs_dir / self.job_id
                crawl_dir = source_root
                output = self._normalize_upload_output()
                crawl_finished.set()
                results = list(job_snapshot.get("items") or [])
                analyzed_ids = {str(item.get("note_id") or "") for item in results}
                analyze_limit = len(self._upload_manifest["assets"])
                skip_final_supplement = False
                crawler_concurrency = request.max_concurrency
            else:
                source_root = self._resolve_source_root(request.source_output_id)
                crawl_dir = source_root / "crawler"
                job_store.log(self.job_id, f"跳过爬取，读取已有输出：{source_root.name}")
                output = self.crawler.load_latest_output(crawl_dir, request.platform)
                for item in output.contents:
                    if "triage_media_binding" in item:
                        self._triage_ready_media(item, output.platform, source_root, collect_media)
                results = []
                analyzed_ids = set()
                analyze_limit = max(0, request.analyze_limit)
                skip_final_supplement = False
                crawler_concurrency = request.max_concurrency

            job_store.log(
                self.job_id,
                f"crawl limits requested: max_notes={request.max_notes}, "
                f"max_total_notes={crawl_total_notes}, "
                f"max_comments={request.max_comments}, "
                f"max_items_per_minute={getattr(request, 'max_items_per_minute', 5)}, "
                f"max_concurrency={request.max_concurrency}, effective_max_concurrency="
                f"{crawler_concurrency}, "
                f"crawler_sleep_seconds={settings.crawler_sleep_seconds}",
            )
            job_store.log(
                self.job_id,
                f"crawler output loaded: contents={len(output.contents)}, comments={len(output.comments)}",
            )
            if dy_creator or selection_limit is not None:
                if request.run_crawler:
                    if not geographic and not dy_creator:
                        enqueue_stream_batch(output.contents, output.comments)
                    (
                        selected_memberships,
                        selected_refs,
                    ) = self.ingestion.validated_selection_for_task(self.job_id, **membership_options)
                else:
                    (
                        selected_memberships,
                        selected_refs,
                    ) = self.ingestion.validated_selection_for_task(
                        self.job_id
                    )
                    if not selected_memberships:
                        output.contents = self._select_distinct_contents(
                            output.contents,
                            output.platform,
                            selection_limit,
                        )
                if (
                    request.run_crawler
                    and not geographic
                    and not selected_memberships
                    and not (dy_creator and checkpoint.get("exhausted"))
                    and not job_store.control(self.job_id).get("no_suspicious_content")
                ):
                    raise RuntimeError(
                        "no_valid_content_selected: crawler returned no content "
                        "with a valid content identity"
                    )
                if not request.run_crawler and not selected_memberships and not output.contents:
                    raise RuntimeError(
                        "no_valid_content_selected: source output contained no content "
                        "with a valid content identity"
                    )
                if selected_memberships:
                    output.contents = [dict(ref["item"]) for ref in selected_refs]
                    output.comments = [
                        dict(comment)
                        for ref in selected_refs
                        for comment in ref.get("comments", [])
                    ]
                skip_final_supplement = False
                job_store.log(
                    self.job_id,
                    f"已从采集结果中选取 {len(output.contents)} 条内容进行研判",
                )
            if (
                request.run_crawler
                and not output.contents
                and not output.comments
                and not job_store.control(self.job_id).get("no_suspicious_content")
            ):
                job_store.log(self.job_id, self._empty_crawl_hint(crawl_dir, request.platform))
            ingested_refs_by_key = {}
            if geographic and request.run_crawler:
                selected_memberships, selected_refs = self.ingestion.validated_selection_for_task(self.job_id)
                ingested_refs_by_key = self._refs_by_content_key(selected_refs)
            elif (dy_creator or selection_limit is not None) and request.run_crawler:
                ingested_refs_by_key = self._refs_by_content_key(selected_refs)
            elif not skip_final_supplement and output.contents:
                ingested_refs_by_key = self._ingest_loaded_output(
                    platform=output.platform,
                    contents=output.contents,
                    comments=output.comments,
                    keyword=request.keyword if request.crawl_mode == "search" else (request.creator_url or request.creator_id),
                    category=request.lexicon_category if getattr(request, "keyword_source", "keyword") == "lexicon" else "",
                    **({"media_source_task_id": source_root.name} if not request.run_crawler and not getattr(self, "_upload_manifest", None) else {}),
                )
                if selection_limit is not None:
                    (
                        selected_memberships,
                        selected_refs,
                    ) = self.ingestion.validated_selection_for_task(self.job_id)
                    ingested_refs_by_key = self._refs_by_content_key(selected_refs)
                for item in results:
                    analyzed_key = str(item.get("content_key") or item.get("note_id") or item.get("url") or "")
                    if analyzed_key:
                        self.ingestion.mark_content_status(
                            output.platform,
                            analyzed_key,
                            "completed",
                            task_id=self.job_id,
                        )
            if getattr(self, "_upload_manifest", None):
                upload_refs = self._validated_upload_refs()
                output.contents = [ref["item"] for ref in upload_refs]
                ingested_refs_by_key = self._refs_by_content_key(upload_refs)
            subject_contents = output.contents
            if getattr(self, "_triage_local_media", False):
                completed_keys = {str(ref.get("content_key")) for ref in
                    self.ingestion.validated_refs_for_task(self.job_id)
                    if ref.get("analyze_status") in {"completed", "skipped"}}
                subject_contents = [item for item in output.contents
                    if content_identity(item, output.platform) not in completed_keys]
            subjects = self._build_subjects(
                output.platform,
                subject_contents,
                output.comments,
                source_root,
                output.creators,
                include_media=collect_media,
            )
            total_comments = sum(len(subject.comments) for subject in subjects)
            job_store.log(self.job_id, f"subjects built: subjects={len(subjects)}, comments={total_comments}")
            job_store.log(self.job_id, f"loaded subjects: {len(subjects)}")

            remaining_limit = max(0, analyze_limit - len(results))
            remaining_subjects = []
            if not skip_final_supplement and remaining_limit > 0:
                remaining_subjects = [
                    subject for subject in subjects if subject.note_id not in analyzed_ids
                ]
                remaining_subjects = self._filter_subjects_for_analysis(
                    output.platform,
                    remaining_subjects,
                    ingested_refs_by_key,
                )
            total = min(len(remaining_subjects), remaining_limit)
            job_store.log(
                self.job_id,
                f"analysis limit applied: analyze_limit={request.analyze_limit}, effective_analyze_limit={analyze_limit}, already_analyzed={len(results)}, will_analyze_remaining={total}",
            )
            batch_size = max(1, getattr(request, "analysis_batch_size", 5))
            analysis_stopped = False
            for batch_start in range(0, total, batch_size):
                if not wait_if_analysis_paused():
                    break
                batch_end = min(batch_start + batch_size, total)
                job_store.log(self.job_id, f"开始补充分析第 {batch_start + 1}-{batch_end}/{total} 条")
                for idx, subject in enumerate(remaining_subjects[batch_start:batch_end], start=batch_start + 1):
                    if not wait_if_analysis_paused():
                        analysis_stopped = True
                        break
                    subject_key = self._subject_content_key(subject, ingested_refs_by_key)
                    subject_ref = ingested_refs_by_key.get(subject_key, {})
                    job_store.log(self.job_id, f"分析第 {idx}/{total} 条：{subject.note_id}")
                    if subject_key:
                        claim = self.ingestion.claim_content_for_analysis(
                            self.job_id,
                            output.platform,
                            subject_key,
                            analyze_limit=analyze_limit,
                            retry_check=wait_if_analysis_paused,
                        )
                        if claim is False:
                            analyzed_ids.add(subject.note_id)
                            continue
                    with _analysis_lock_for(self.job_id):
                        try:
                            self._begin_subject_audit()
                            result = self._analyze_subject(subject)
                            self._assert_authoritative_provider_healthy()
                        except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError):
                            raise
                        except Exception as exc:
                            self._record_subject_failure(output.platform, subject_key, subject, exc)
                            analyzed_ids.add(subject.note_id)
                            continue
                        result_path = self._write_result_json(subject.note_id, result)
                        persisted = self._persist_audit_result(
                            platform=output.platform,
                            content_key=subject_key or subject.note_id,
                            result=result,
                            result_path=result_path,
                            content_id=subject_ref.get("content_id"),
                        )
                        if subject_key:
                            self.ingestion.mark_content_status(
                                output.platform,
                                subject_key,
                                "completed",
                                str(result_path),
                                task_id=self.job_id,
                                audit_result_id=int((persisted or {}).get("audit_result_id") or (persisted or {}).get("id") or 0) or None,
                            )
                    results.append(persisted or result)
                    analyzed_ids.add(subject.note_id)
                    job_store.update(self.job_id, items=results)
                    job_store.log(self.job_id, f"完成第 {idx}/{total} 条：{subject.note_id}")
                if analysis_stopped:
                    break

            final_control = job_store.control(self.job_id)
            stats = self.ingestion.stats_for_task(self.job_id)
            completed_analysis_status = (
                "partial"
                if stats.get("failed_analysis_count", 0) > 0
                else "pending"
                if stats.get("queued_analysis_count", 0) > 0 or stats.get("analyzing_count", 0) > 0
                else "completed"
                if stats.get("completed_analysis_count", 0) > 0
                else "idle"
            )
            if getattr(request, "run_crawler", False) and not crawl_epoch_is_current():
                job_store.log(
                    self.job_id,
                    "旧采集轮次已结束，忽略其终态回写",
                    stage="control",
                )
            elif final_control.get("stop_all_requested"):
                job_store.update(
                    self.job_id,
                    status="stopped",
                    crawl_status="stopped",
                    analysis_status="stopped",
                    items=results,
                )
                job_store.log(self.job_id, "任务已停止")
            elif final_control.get("analysis_stop_requested"):
                reset_count = self.ingestion.reset_analyzing_for_task(self.job_id)
                job_store.update(
                    self.job_id,
                    status="analysis_stopped",
                    analysis_status="stopped",
                    items=results,
                )
                suffix = f"，{reset_count} 条处理中内容已回到待分析" if reset_count else ""
                job_store.log(self.job_id, f"分析已停止，可点击继续分析{suffix}")
            elif final_control.get("analysis_paused"):
                reset_count = self.ingestion.reset_analyzing_for_task(self.job_id)
                job_store.update(
                    self.job_id,
                    status="analysis_paused",
                    analysis_status="paused",
                    items=results,
                )
                job_store.log(self.job_id, "任务采集结束，分析保持暂停")
            elif final_control.get("crawl_stop_requested") or (geographic and final_control.get("geographic_incomplete")):
                job_store.update(
                    self.job_id,
                    status="crawl_paused",
                    crawl_status="stopped",
                    analysis_status=completed_analysis_status,
                    items=results,
                )
                job_store.log(self.job_id, "任务采集已暂停，已处理当前可分析内容")
            else:
                recovery_summary = self._collection_recovery_summary(job_store)
                job_store.update(
                    self.job_id,
                    status="completed",
                    crawl_status="completed" if request.run_crawler else "skipped",
                    analysis_status=completed_analysis_status,
                    items=results,
                    **({'collection_recovery': recovery_summary} if recovery_summary is not None else {}),
                )
                self._collection_recovery_summary_committed = recovery_summary is not None
                job_store.log(self.job_id, "任务完成")
        except AuditProviderUnavailableError as exc:
            self._assert_geographic_lease()
            if getattr(request, "run_crawler", False) and not crawl_epoch_is_current():
                job_store.log(self.job_id, "旧采集轮次审核服务不可用，未覆盖当前轮次状态")
                return
            job_store.update(
                self.job_id,
                status="failed",
                analysis_status="failed",
                error="audit_provider_unavailable: 审核服务当前不可用",
            )
            job_store.update_control(
                self.job_id,
                failure=failure_metadata(
                    "audit_provider_unavailable", "审核服务当前不可用"
                ),
            )
            job_store.log(
                self.job_id,
                f"任务失败：audit_provider_unavailable: {exc}",
                level="error",
                reason="审核服务当前不可用",
                error_code="audit_provider_unavailable",
                retryable=True,
                action="retry_later",
            )
        except AuditProviderCallError as exc:
            self._assert_geographic_lease()
            if getattr(request, "run_crawler", False) and not crawl_epoch_is_current():
                job_store.log(self.job_id, "旧采集轮次审核调用失败，未覆盖当前轮次状态")
                return
            job_store.update(
                self.job_id,
                status="failed",
                analysis_status="failed",
                error="audit_provider_failed: 审核服务调用失败",
            )
            job_store.update_control(
                self.job_id,
                failure=failure_metadata("audit_provider_failed", "审核服务调用失败"),
            )
            job_store.log(
                self.job_id,
                f"任务失败：audit_provider_failed: {exc}",
                level="error",
                reason="审核服务调用失败",
                error_code="audit_provider_failed",
                retryable=True,
                action="retry_later",
            )
        except RecoveryDeferred as exc:
            self._assert_geographic_lease()
            self._record_collection_error_diagnostic(exc, phase="recovery_deferred")
            # The fenced JobStore acquires the target writer first, then holds
            # health.commit_guard through COMMIT (never invert the lock order).
            try:
                job_store.update_control(self.job_id, collection_recovery_reason=exc.reason)
            except Exception:
                # A projection error cannot erase the original unknown outcome.
                raise exc
            raise
        except CollectionRouteError as exc:
            self._assert_geographic_lease()
            first_error = getattr(self, "_stream_route_error", None) or exc
            self._record_route_block(first_error, caught_error=exc)
            raise first_error from None
        except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError):
            raise
        except Exception as exc:
            self._assert_geographic_lease()
            stream_route_error = getattr(self, "_stream_route_error", None)
            secondary_route_error = (isinstance(exc, CrawlerVerificationError)
                                     and getattr(stream_route_error, 'code', None) == 'PROXY_UNAVAILABLE')
            if stream_route_error is not None and not secondary_route_error:
                self._record_route_block(stream_route_error, caught_error=exc)
                raise stream_route_error from None
            if getattr(request, "run_crawler", False) and not crawl_epoch_is_current():
                job_store.log(self.job_id, f"旧采集轮次异常结束，未覆盖当前轮次状态：{exc}")
                return
            if getattr(request, "run_crawler", False):
                self._record_collection_error_diagnostic(exc, phase="pipeline_exception")
            if isinstance(exc, CrawlerVerificationError):
                if (crawler_account_id and not getattr(exc, "account_risk_recorded", False)
                        and not getattr(exc, "verification_delivery_pending", False)):
                    AccountRotationManager(crawler_account_store, auth_state_cipher).cool_down_after_risk(
                        crawler_account_id)
                if self._geographic_entry:
                    from .geographic_recovery import GEOGRAPHIC_VERIFICATION_MESSAGE
                    message = GEOGRAPHIC_VERIFICATION_MESSAGE
                else:
                    message = "已收到平台验证信号，请在账号管理中核验后再继续采集。登录态未判定失效。"
                if (getattr(self, '_ordinary_recovery_enabled', False)
                        or getattr(self, '_geographic_recovery_enabled', False)):
                    # Preserve the challenged work; another account is not proof
                    # that this operation's platform verification was cleared.
                    deferred = RecoveryDeferred('platform_verification_required')
                    deferred.recovery_runner = getattr(self, '_collection_recovery_runner', None)
                    raise deferred from exc
                exc = RuntimeError("crawler_account_verification_required: " + message)
            elif isinstance(exc, CrawlerAuthenticationError):
                if crawler_account_id and not getattr(exc, "account_risk_recorded", False):
                    crawler_account_store.mark_expired(crawler_account_id, "登录态已失效")
                exc = RuntimeError("crawler_account_login_required: 采集账号登录态已失效，请重新登录。")
            elif isinstance(exc, CrawlerRateLimitError):
                exc = RuntimeError("crawler_rate_limited: 平台请求限流，请等待冷却结束后再继续。")
            error_text = str(exc)
            error_code = error_text.split(":", 1)[0].strip()
            current = job_store.get(self.job_id) or {}
            crawl_status = str(current.get("crawl_status") or "")
            failure = failure_metadata(error_code, error_text)
            analysis_status = "failed"
            if failure.get("recoverable") and failure.get("stage") == "crawl":
                stats = self.ingestion.stats_for_task(self.job_id)
                analysis_status = (
                    "pending" if stats.get("queued_analysis_count") or stats.get("analyzing_count")
                    else "partial" if stats.get("failed_analysis_count")
                    else "completed" if stats.get("completed_analysis_count")
                    else "idle"
                )
            job_store.update(
                self.job_id,
                status="failed",
                crawl_status=(crawl_status if crawl_status in {"completed", "stopped", "skipped"} else "failed"),
                analysis_status=analysis_status,
                error=str(exc),
            )
            job_store.update_control(
                self.job_id,
                failure=failure,
            )
            job_store.log(
                self.job_id,
                f"任务失败：{exc}",
                level="error",
                reason=error_text,
                error_code=error_code or "task_failed",
                retryable=error_code in {
                    "crawler_account_verification_required",
                    "crawler_account_login_required",
                    "crawler_rate_limited",
                    "crawler_browser_initialization_failed",
                    "crawler_scheduler_database_busy",
                },
                action="retry_after_recovery",
            )
        finally:
            self._direct_egress_pin = None
            recovery_runner = getattr(self, '_collection_recovery_runner', None)
            if recovery_runner is not None and not self._collection_recovery_summary_committed:
                original_error = sys.exc_info()[1]
                try:
                    summary = self._collection_recovery_summary(job_store)
                    # _fenced_job_store / FencedConnection holds commit_guard
                    # after acquiring the target writer, including this projection.
                    job_store.update(self.job_id, collection_recovery=summary)
                except Exception:
                    if not isinstance(original_error, (RecoveryDeferred, InvestigationCreationError, RecoveryWaitExhausted)):
                        raise
                    # Original unknown/lease-loss remains the recovery boundary;
                    # the next invocation recomputes this deterministic projection.

    def _collection_recovery_summary(self, job_store):
        reader = getattr(self, '_collection_recovery_summary_reader', None)
        if reader is not None:
            return reader()
        from .collection_recovery_reporting import read_recovery_summary
        runner = getattr(self, '_collection_recovery_runner', None)
        if runner is None:
            # A marked analysis-only recovery must not interpret absent in-memory
            # collection machinery as proof that no recovery occurred.
            from backend.task_admission.execution import current_execution
            execution = current_execution()
            if execution is not None:
                row = execution[0].for_task(execution[1])
                payload = json.loads(row['payload_json']) if row else {}
                if type(payload.get('collection_recovery_protocol')) is int and payload['collection_recovery_protocol'] in {1, 2}:
                    raise RecoveryDeferred('recovery_summary_reconciliation_required')
            return None
        return read_recovery_summary(runner.recovery, job_store,
            geographic=getattr(self, '_collection_recovery_geographic', None),
            binding=getattr(self, '_collection_recovery_binding', None)
                if getattr(self, '_geographic_recovery_enabled', False) else None,
            check=self._assert_execution_health, busy_root=runner.root,
            health=getattr(self, '_execution_health', None))

    @contextmanager
    def _geographic_route_operation(self, platform: str, account_id: str, leased_ids: set[str]):
        # The outer account lease and rotation leases stay held for the whole
        # geographic run. Recheck eligibility and grants before every network call.
        self._assert_geographic_lease()
        allowed = _authorized_crawler_account_ids(self.job_id)
        if account_id not in leased_ids or (allowed is not None and account_id not in allowed):
            raise PermissionError("geographic account is not authorized and leased")
        if account_id not in {item['id'] for item in crawler_account_store.available_accounts(platform)}:
            # A long candidate/analysis stage can outlive the exit-observation
            # TTL. Refresh only this already authorized leased account through
            # the same claim/echo path used at dispatch; never relax eligibility.
            owner = str((job_store.get(self.job_id) or {}).get("owner_user_id") or "local-user")
            AccountRotationManager(crawler_account_store).refresh_authorized(platform, owner, {account_id})
            self._assert_geographic_lease()
            allowed = _authorized_crawler_account_ids(self.job_id)
            if allowed is not None and account_id not in allowed:
                raise PermissionError("geographic account authorization changed")
            if account_id not in {item['id'] for item in crawler_account_store.available_accounts(platform)}:
                raise CollectionRouteError("SUPPLEMENT_DEFERRED")
        with self._route_operation(account_id, retain_direct=True) as route:
            self._assert_geographic_lease()
            allowed = _authorized_crawler_account_ids(self.job_id)
            if allowed is not None and account_id not in allowed:
                raise PermissionError("geographic account authorization changed")
            if account_id not in {item['id'] for item in crawler_account_store.available_accounts(platform)}:
                raise CollectionRouteError("SUPPLEMENT_DEFERRED")
            crawler_account_store.mark_used(account_id)
            yield route

    @contextmanager
    def _recovery_route_operation(self, account_id: str):
        """One fresh authority per READ; the shared runner owns capacity waiting."""
        from .collection_recovery_runner import RecoveryDeferred
        self._assert_geographic_lease()
        self._assert_collection_execution()
        if get_current_route_context() is not None:
            raise RecoveryDeferred('previous_route_still_bound')
        owner = str((job_store.get(self.job_id) or {}).get('owner_user_id') or 'local-user')
        pin = getattr(self, '_direct_egress_pin', None)
        from .crawler_route import reserve_route_execution
        bundle = reserve_route_execution(account_id, self.job_id, owner,
            account_store=getattr(self.crawler, 'account_store', None) or crawler_account_store,
            investigation_collection=True,
            **({'direct_egress_pin': pin} if pin is not None else {}))
        previous = getattr(self, '_collection_route_context', None)
        self._collection_route_context = bundle
        try:
            with route_execution_context(bundle):
                yield bundle
        finally:
            try:
                flush = getattr(self, '_route_flush_pending', None)
                if flush is not None:
                    flush()
            finally:
                self._collection_route_context = previous
                if bundle.close() is not True:
                    raise RecoveryDeferred('route_close_unconfirmed')

    @contextmanager
    def _route_operation(self, account_id: str, *, retain_direct: bool = False):
        account = crawler_account_store.get(account_id) if account_id else None
        current = get_current_route_context()
        if (account or {}).get("proxy_required") or getattr(current, "snapshot", None) is not None:
            job_store.update_control(self.job_id, collection_proxy_required=True)
        if (current is not None and current.account_id == account_id
                and (not retain_direct or getattr(current, "snapshot", None) is not None)):
            with current.borrow(execution_id=self.job_id, account_id=account_id) as borrowed:
                previous = getattr(self, "_collection_route_context", None)
                self._collection_route_context = borrowed
                try:
                    yield borrowed
                finally:
                    try:
                        flush = getattr(self, "_route_flush_pending", None)
                        if flush is not None:
                            flush()
                    finally:
                        self._collection_route_context = previous
            return
        pin = getattr(self, "_direct_egress_pin", None)
        if not account_id or (pin is None and not retain_direct and not getattr(settings, "crawler_proxy_enabled", False) and not (account or {}).get("proxy_required")):
            yield None
            return
        job = job_store.get(self.job_id) or {}
        owner = str(job.get("owner_user_id") or "local-user")
        def acquire():
            return acquire_route_execution(account_id, self.job_id, owner, account_store=crawler_account_store,
                investigation_collection=True, **({"direct_egress_pin": pin} if pin is not None else {}))

        if current is not None:
            # A nested owner may itself hold the last exit slot. Never wait for
            # capacity that only this caller can release, or close its route.
            bundle = acquire()
        else:
            from .route_capacity_wait import acquire_with_capacity_wait

            def check():
                self._assert_geographic_lease()
                execution = getattr(self, '_admission_execution', None)
                if execution:
                    from backend.task_admission.execution import assert_execution
                    self._assert_collection_execution(execution)
                control = job_store.control(self.job_id)
                if control.get('crawl_stop_requested') or control.get('stop_all_requested'):
                    raise CollectionRouteError('SUPPLEMENT_DEFERRED')

            def waiting(reason):
                with self._geographic_commit_guard():
                    job_store.update_control(self.job_id, route_capacity_waiting=bool(reason),
                                             route_capacity_wait_reason=reason,
                                             **({'route_capacity_wait_timed_out': False} if reason else {}))
                    if reason:
                        job_store.log(self.job_id, '采集资源暂被占用，正在等待可用容量',
                                      stage='crawl', reason=reason)

            try:
                bundle = acquire_with_capacity_wait(acquire, check=check, on_wait=waiting,
                    max_wait=settings.crawler_route_capacity_wait_seconds)
            except CollectionRouteError as exc:
                if getattr(exc, 'wait_timed_out', False):
                    with self._geographic_commit_guard():
                        job_store.update_control(self.job_id, route_capacity_wait_timed_out=True,
                                                 route_capacity_wait_reason=exc.reason)
                        job_store.log(self.job_id, '等待采集容量已达上限，已保留现有进度',
                                      stage='crawl', reason=exc.reason, error_code=exc.code,
                                      retryable=True, action='retry_after_recovery')
                raise
        previous = getattr(self, "_collection_route_context", None)
        self._collection_route_context = bundle
        try:
            with route_execution_context(bundle):
                yield bundle
        finally:
            try:
                flush = getattr(self, "_route_flush_pending", None)
                if flush is not None:
                    flush()
            finally:
                self._collection_route_context = previous
                bundle.close()

    def _handle_stream_route_error(self, exc: CollectionRouteError, entry, route_context=None) -> None:
        if exc.code == 'PROXY_UNAVAILABLE' and getattr(route_context, 'account_risk_recorded', False):
            # Revoking this account's admission also stops its in-flight media requests.
            error = CrawlerVerificationError("采集账号触发平台验证")
            error.account_risk_recorded = True
            raise error from exc
        if exc.code in {"PROXY_BUSY", "SUPPLEMENT_DEFERRED"}:
            if not settings.crawler_safety_enabled:
                job_store.update_control(self.job_id, analysis_stop_requested=True)
            return
        if getattr(self, "_stream_route_error", None) is None:
            self._stream_route_error = exc
        # Stop the in-flight adapter immediately, before shared event persistence.
        job_store.update_control(self.job_id, crawl_stop_requested=True,
                                 **({} if settings.crawler_safety_enabled else {'analysis_stop_requested':True}),
                                 collection_route_error=self._stream_route_error.code)
        item = entry.get("item") if isinstance(entry, dict) else next(iter(entry[0]), {})
        source = (item or {}).get("collection_route_provenance")
        if source is not None and route_context is not None:
            from .crawler_route import stop_source_route
            try:
                stop_source_route(source, exc.code, route_context=route_context)
            except Exception:
                # Retain the original route failure while exposing missing shared-stop evidence.
                job_store.update_control(self.job_id, collection_route_stop_marker_failed=True)
                job_store.log(self.job_id, "代理来源停止标记写入失败；本任务已暂停", level="error",
                              error_code=exc.code, action="retry_after_recovery")

    def _record_collection_error_diagnostic(self, exc, *, phase, caught_error=None):
        """Keep the actual throw sites without publishing transport secrets.

        Diagnostics are observational: neither a write failure nor an additional
        exception chain may change the existing recovery/stop decision.
        """
        try:
            def describe(error):
                chain, seen = [], set()
                while error is not None and id(error) not in seen:
                    seen.add(id(error))
                    frames = [{"file": frame.filename, "line": frame.lineno,
                               "function": frame.name}
                              for frame in traceback.extract_tb(error.__traceback__)]
                    record = {"error_type": type(error).__name__, "stack_frames": frames}
                    # No raw exception text, source lines, locals or request URLs.
                    for field in ("code", "reason"):
                        value = getattr(error, field, None)
                        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{1,128}", value):
                            record[field] = value
                    attempt_id = getattr(error, "crawler_attempt_id", None)
                    if isinstance(attempt_id, str) and re.fullmatch(r"[a-f0-9]{32}", attempt_id):
                        record["crawler_attempt_id"] = attempt_id
                    chain.append(record)
                    error = error.__cause__ or error.__context__
                return chain

            trace_id = str(time_ns())
            record = {"trace_id": trace_id, "job_id": self.job_id, "phase": phase,
                      "exception_chain": describe(exc)}
            if caught_error is not None and caught_error is not exc:
                record["caught_exception_chain"] = describe(caught_error)
            path = settings.outputs_dir / self.job_id / "collection_failures" / f"{trace_id}.json"
            saved = self._save_audit_trace(path, record, [], [], label="采集流程")
            if saved:
                origin = next((item["stack_frames"][-1] for item in reversed(record["exception_chain"])
                               if item["stack_frames"]), None)
                location = (f"{Path(origin['file']).name}:{origin['line']}:{origin['function']}"
                            if origin else "无异常栈")
                try:
                    job_store.log(self.job_id,
                        f"采集错误诊断已保存：阶段={phase}，异常={type(exc).__name__}，"
                        f"位置={location}，诊断=collection_failures/{path.name}",
                        stage="pipeline", level="warning")
                except Exception:
                    pass
            return saved
        except Exception:
            # Preserve the original exception and its control-flow semantics.
            return None

    def _record_route_block(self, exc: CollectionRouteError, *, caught_error=None) -> None:
        self._record_collection_error_diagnostic(exc, phase="route_block", caught_error=caught_error)
        deferred = exc.code in {"PROXY_BUSY", "SUPPLEMENT_DEFERRED"}
        self.ingestion.reset_analyzing_for_task(self.job_id)
        current = job_store.get(self.job_id) or {}
        job_store.update(self.job_id, status="crawl_paused" if deferred else "interrupted",
                         crawl_status=current.get("crawl_status") if current.get("crawl_status") in {"completed", "skipped"} else "stopped",
                         analysis_status="pending", error=exc.code)
        job_store.update_control(self.job_id, failure=failure_metadata(exc.code, exc.code),
                                 **({'collection_partial':True, 'network_deferred':True} if settings.crawler_safety_enabled else {}))
        job_store.log(self.job_id, exc.code, level="error", error_code=exc.code,
                      retryable=deferred, action="retry_after_recovery")

    def _begin_subject_audit(self) -> None:
        # A previous post's error must not poison the next post's valid result.
        if hasattr(getattr(self, "qwen", None), "provider_failure"):
            self.qwen.provider_failure = ""

    def _record_subject_failure(self, platform, content_key, subject, exc) -> None:
        self._assert_geographic_lease()
        if content_key:
            self.ingestion.mark_content_status(platform, content_key, "failed", task_id=self.job_id)
        chain = []
        cause = exc
        while cause is not None and id(cause) not in {id(e) for e in chain}:
            chain.append(cause)
            cause = cause.__cause__ or cause.__context__
        provider_failure = bool(getattr(getattr(self, "qwen", None), "provider_failure", "")) or any(
            isinstance(e, (QwenProviderError, AuditProviderUnavailableError)) for e in chain)
        if isinstance(exc, AuditProviderCallError) and any(
            isinstance(e, (requests.RequestException, TimeoutError)) for e in chain
        ):
            provider_failure = True
        # Preserve error types/status only: raw network errors can contain credentials.
        statuses = [e.response.status_code for e in chain
                    if isinstance(e, requests.HTTPError) and e.response is not None]
        # Per-post failures never issue user controls or impose a failure-count
        # circuit breaker. Drain the selected posts so valid results can report.
        messages = [str(e).lower() for e in chain]
        messages.extend(e.response.text.lower() for e in chain
                        if isinstance(e, requests.HTTPError) and e.response is not None)
        oom = any(isinstance(e, ASROutOfMemoryError) or is_asr_oom(e) for e in chain) or any(is_asr_oom(m) for m in messages)
        content_blocked = is_content_blocked(exc)
        self._begin_subject_audit()
        folder = settings.outputs_dir / self.job_id / "post_failures"
        from backend.uploaded_media.staging import UploadMediaNotReady
        if isinstance(exc, UploadMediaNotReady):
            reason, error_code = str(exc), "upload_media_not_ready"
        elif oom:
            reason = "语音转写 GPU 显存不足，当前帖子未完成审核"
            error_code = "asr_gpu_out_of_memory"
        elif content_blocked:
            reason = "模型供应商内容安全检查拦截，本帖审核未完成，不代表已判定违规"
            error_code = "audit_content_blocked"
        elif any(isinstance(e, AuditProviderUnavailableError) for e in chain):
            reason = "审核服务未配置或不可用，当前帖子未完成审核"
            error_code = "audit_provider_unavailable"
        elif statuses:
            reason = f"审核接口返回 HTTP {statuses[-1]}"
            error_code = f"audit_http_{statuses[-1]}"
        elif any(isinstance(e, (QwenTimeoutError, requests.Timeout, TimeoutError)) for e in chain):
            reason = "审核请求超时，当前请求补试已结束"
            error_code = "audit_timeout"
        elif any(isinstance(e, AudioExtractionError) for e in chain):
            reason = "视频音频抽取失败；详见 ffmpeg 诊断"
            error_code = "audio_extraction_failed"
        elif any(isinstance(e, FusionAuditContractError) for e in chain):
            reason = "审核输出不满足证据或格式合同；详见阶段诊断"
            error_code = "fusion_contract_invalid"
        else:
            reason = "审核步骤执行异常；详见阶段诊断"
            error_code = "post_audit_failed"
        record = {"note_id": subject.note_id, "content_key": content_key, "reason": reason,
                  "error_code": error_code,
                  "stage": getattr(self, "_current_audit_stage", "post_audit"),
                  "error_type": type(exc).__name__, "cause_types": [type(e).__name__ for e in chain],
                  "http_statuses": statuses, "action": "skip_post"}
        if getattr(self, "_upload_manifest", None):
            for order, asset in enumerate(self._upload_manifest["assets"]):
                if asset["id"] == subject.note_id:
                    record.update(upload_attachment=dict(asset), upload_order=order)
                    break
        record["diagnostic_paths"] = list(dict.fromkeys(
            path for error in chain
            for path in getattr(error, "diagnostic_paths", [])
        ))
        record["diagnostic_write_errors"] = [
            detail for error in chain
            for detail in getattr(error, "diagnostic_write_errors", [])
        ]
        record["audio_extraction_diagnostics"] = [
            e.audio_extraction_diagnostic for e in chain
            if getattr(e, "audio_extraction_diagnostic", None)
        ]
        with self._geographic_commit_guard():
            folder.mkdir(parents=True, exist_ok=True)
            self._write_execution_json(folder / f"{subject.note_id}-{time_ns()}.json", record)
            job_store.log(
                self.job_id,
                f"笔记 {subject.note_id}：{reason}；已记录并跳过",
                level="error",
                reason=reason,
                error_code=error_code,
                retryable=bool(provider_failure and not oom and not content_blocked
                               and not any(code in {401, 402, 403} for code in statuses)),
                action=record["action"],
            )

    def _assert_authoritative_provider_healthy(self) -> None:
        if not getattr(self, "authoritative_m3", False):
            return
        qwen = getattr(self, "qwen", None)
        provider_failure = str(getattr(qwen, "provider_failure", "") or "")
        if provider_failure:
            raise AuditProviderCallError(provider_failure)

    @staticmethod
    def _asr_request_failure_code(exc: Exception) -> str:
        # Only called at the transcribe boundary, after the client's retries.
        # Do not classify generic OSError (disk/permissions), API rejection,
        # configuration, cancellation or translation failures as a missing voice track.
        if isinstance(exc, (TimeoutError, requests.Timeout)):
            return "asr_request_timeout"
        if isinstance(exc, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
            return ""
        if isinstance(exc, (ConnectionError, requests.ConnectionError, ConnectionClosed)):
            return "asr_connection_failed"
        return ""

    def _record_audit_gap(self, exc: Exception, *, stage: str, label: str,
                          source: str = "", start=None, end=None,
                          note_id: str = "", **metadata) -> dict:
        """Persist an explicitly supported, diagnosed stage failure."""
        contract_error = exc if isinstance(exc, FusionAuditContractError) else (
            exc.__cause__ if isinstance(exc, AuditProviderCallError) else None
        )
        diagnostic_refs = getattr(contract_error, "diagnostic_refs", [])
        contract_failed = (stage == "fusion_audit"
                           and isinstance(contract_error, FusionAuditContractError)
                           and bool(diagnostic_refs))
        asr_code = self._asr_request_failure_code(exc) if stage == "asr_transcription" else ""
        if not contract_failed and not asr_code and not is_content_blocked(exc):
            raise exc
        error_code = asr_code or ("fusion_contract_invalid" if contract_failed else "audit_content_blocked")
        reason = ("综合研判输出未通过证据或格式校验，有限重试已结束；保留已完成阶段结果，需人工复核"
                  if contract_failed else "模型供应商内容安全检查拦截，需人工复核；不代表已判定违规")
        if asr_code:
            reason = ("语音转写请求超时" if asr_code == "asr_request_timeout" else "语音转写连接失败") + (
                "，请求重试已结束；语音未审，需人工复核，不代表无语音或无风险"
            )
        def seconds(value):
            if isinstance(value, bool) or value is None or value == "":
                return None
            try:
                number = float(value)
                return number if math.isfinite(number) and number >= 0 else None
            except (ValueError, TypeError):
                return None
        start, end = seconds(start), seconds(end)
        if start is not None and end is not None and end < start:
            start, end = None, None
        gap = {
            "stage": stage, "label": label, "source": source,
            "status": "unreviewed", "error_code": error_code,
            "reason": reason,
            "manual_review_required": True, "start": start, "end": end,
            **metadata,
        }
        if contract_failed:
            gap["diagnostic_refs"] = diagnostic_refs
        # Initialized before any per-post worker threads start.
        if not hasattr(self, "_audit_gaps"):
            self._audit_gaps = []
        self._audit_gaps.append(gap)
        note_id = note_id or getattr(self, "_audit_note_id", "")
        folder = settings.outputs_dir / self.job_id / "audit_gaps"
        self._write_execution_json(folder / f"{note_id or 'content'}-{time_ns()}.json",
                                   {"note_id": note_id, "action": "skip_unit", **gap})
        job_store.log(self.job_id, f"笔记 {note_id}：{label}未完成，{reason}；继续其余部分",
                      level="warning", error_code=error_code, retryable=False, action="skip_unit")
        return gap

    def _partial_fusion_result(self, subject: AuditSubject, evidence_index: dict) -> dict:
        # No replacement model call and no invented verdict. Keep validated
        # stage evidence for manual review; fusion has not confirmed context.
        return {
            "content_title": self._fallback_content_title({}, subject),
            "summary": "整帖汇总未完成；保留已完成阶段的证据，需人工复核整体语境。",
            "decision_suggestion": "review", "risk_level_suggestion": "unknown",
            "evidence_items": [dict(item, fusion_status="unreviewed")
                               for item in evidence_index.get("evidence_catalog", [])
                               if item.get("evidence_risk_level") in {"low", "medium", "high"}],
            "rule_matches": [], "completion_status": "unreviewed",
        }

    def resume_pending_analysis(self, analyze_limit: int = 0, analysis_batch_size: int = 5,
                                *, preserve_control: bool = False) -> None:
        from backend.task_admission.execution import current_execution, collection_recovery_protocol
        self._admission_execution = current_execution()
        if self._admission_execution is not None:
            row = self._admission_execution[0].for_task(self._admission_execution[1])
            payload = json.loads(row['payload_json']) if row else {}
            protocol = collection_recovery_protocol(payload)
            marked = (row is not None and row['kind'] == 'investigation'
                and protocol is not None)
            self._ordinary_recovery_enabled = marked and protocol == 1
            self._geographic_recovery_enabled = marked and protocol == 2
        if settings.app_auth_mode == "required":
            self._assert_collection_execution()
        with _analysis_lock_for(self.job_id):
            self._resume_pending_analysis(analyze_limit, analysis_batch_size, preserve_control=preserve_control)

    def _resume_pending_analysis(self, analyze_limit: int = 0, analysis_batch_size: int = 5,
                                 *, preserve_control: bool = False) -> None:
        job_store = self._fenced_job_store()
        try:
            job = job_store.get(self.job_id)
            if not job:
                return
            verified = self._verified_m3_snapshot()
            self._configure_upload_source(verified, job.get("crawl_mode"))
            if job.get('crawl_mode') == 'detail' and verified is None:
                raise ValueError('single-post analysis requires a verified frozen Run')
            if (verified or job).get('crawl_mode') == 'detail' and not getattr(self, '_ordinary_recovery_enabled', False):
                raise RecoveryDeferred('single_post_recovery_not_enabled')
            if job.get("geographic_plan") and not (verified or {}).get("geographic_plan"):
                raise ValueError("geographic analysis requires a verified frozen Run")
            if verified is not None:
                self._geographic_entry = bool(verified.get("geographic_plan"))
                if verified.get("crawl_mode") == "detail":
                    self.ingestion.bind_task_scope(self.job_id, verified["platform"],
                        verified["post_url"].rsplit("/", 1)[-1])
            job_store = self._fenced_job_store()
            if verified is not None:
                job = {**job, **verified, "current_audit_config_revision_id": verified["_verified_audit_config_revision_id"]}
                analyze_limit = len(self._upload_manifest["assets"]) if getattr(self, "_upload_manifest", None) else verified["analyze_limit"]
                analysis_batch_size = verified["analysis_batch_size"]
                self.authoritative_m3 = True
            platform = str(job.get("platform") or "xhs")
            self._triage_local_media = bool((job.get("control") or {}).get("triage_local_media"))
            collect_media = bool(job.get("collect_media", True))
            self._geographic_collect_media = collect_media
            source_root = self._resume_source_root(job)
            if getattr(self, "_upload_manifest", None):
                memberships, _ = self.ingestion.validated_selection_for_task(self.job_id)
                if not memberships:
                    output = self._normalize_upload_output()
                    self._ingest_loaded_output(platform="local", contents=output.contents,
                                               comments=[], keyword="")
                self._validated_upload_refs()
                self.ingestion.reset_analyzing_for_task(self.job_id)
                refs = [ref for ref in self._validated_upload_refs()
                        if ref["analyze_status"] in {"queued", "failed"}]
            else:
                refs = self.ingestion.pending_for_task(self.job_id, limit=max(0, analyze_limit))
            existing_items = job.get("items") or []
            results = list(existing_items)
            analyzed_ids = {str(item.get("note_id") or "") for item in results if item.get("note_id")}
            job_store.update(self.job_id, status="analysis_running", analysis_status="running")
            self.audit_config_revision_id = str(job.get("current_audit_config_revision_id") or "")
            self.rule_snapshot = self._rule_snapshot_from_source(job)
            self._set_prompt_context(
                self._prompt_category_from_source(job),
                self._prompt_profile_from_source(job),
            )
            if not preserve_control:
                job_store.update_control(
                    self.job_id,
                    analysis_paused=False,
                    analysis_stop_requested=False,
                    stop_all_requested=False,
                )
            if source_root.resolve() != (settings.outputs_dir / self.job_id).resolve():
                job_store.log(self.job_id, f"继续分析复用已有输出媒体目录：{source_root.name}")
            if not collect_media:
                job_store.log(
                    self.job_id,
                    "继续分析时图片与视频审核保持关闭：仅处理帖子文本和已采集评论",
                    stage="configuration",
                    level="info",
                    reason="任务冻结参数 collect_media=false",
                    retryable=False,
                    action="skip_image_and_video_analysis",
                )
            if self._analysis_media_scope() == "image_text" and not getattr(self, "_upload_manifest", None):
                job_store.log(self.job_id, "继续分析范围：仅分析图文内容，视频内容将跳过")
            job_store.log(self.job_id, f"继续分析开始：待处理 {len(refs)} 条")
            def analysis_can_continue():
                if settings.app_auth_mode == "required":
                    self._assert_collection_execution()
                current = job_store.control(self.job_id)
                return not any(current.get(key) for key in (
                    "stop_all_requested", "analysis_stop_requested", "analysis_paused"))

            batch_size = max(1, analysis_batch_size)
            for batch_start in range(0, len(refs), batch_size):
                if settings.app_auth_mode == "required":
                    self._assert_collection_execution()
                current_control = job_store.control(self.job_id)
                if current_control.get("stop_all_requested") or current_control.get("analysis_stop_requested") or current_control.get("analysis_paused"):
                    break
                batch = refs[batch_start:batch_start + batch_size]
                for ref in batch:
                    current_control = job_store.control(self.job_id)
                    if current_control.get("stop_all_requested") or current_control.get("analysis_stop_requested") or current_control.get("analysis_paused"):
                        break
                    content_key = str(ref.get("content_key") or "")
                    subjects = self._build_subjects(
                        platform,
                        [ref["item"]],
                        ref.get("comments", []),
                        source_root,
                        include_media=collect_media,
                    )
                    for subject in subjects:
                        subject_key = content_key or content_identity(ref["item"], platform) or subject.note_id
                        if subject.note_id in analyzed_ids:
                            continue
                        if not self._should_analyze_subject(subject):
                            analyzed_ids.add(subject.note_id)
                            self._mark_subject_skipped(platform, subject_key, subject)
                            continue
                        analyzed_ids.add(subject.note_id)
                        job_store.log(self.job_id, f"继续分析：{subject.note_id}")
                        claim = self.ingestion.claim_content_for_analysis(
                            self.job_id,
                            platform,
                            subject_key,
                            analyze_limit=max(0, analyze_limit),
                            retry_check=analysis_can_continue,
                        )
                        if claim is False:
                            continue
                        try:
                            self._begin_subject_audit()
                            result = self._analyze_subject(subject)
                            self._assert_authoritative_provider_healthy()
                        except CollectionRouteError:
                            raise
                        except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError):
                            raise
                        except Exception as exc:
                            self._record_subject_failure(platform, subject_key, subject, exc)
                            analyzed_ids.add(subject.note_id)
                            continue
                        result_path = self._write_result_json(subject.note_id, result)
                        persisted = self._persist_audit_result(
                            platform=platform,
                            content_key=subject_key,
                            result=result,
                            result_path=result_path,
                            content_id=ref.get("content_id"),
                        )
                        self.ingestion.mark_content_status(
                            platform,
                            subject_key,
                            "completed",
                            str(result_path),
                            task_id=self.job_id,
                            audit_result_id=int((persisted or {}).get("audit_result_id") or (persisted or {}).get("id") or 0) or None,
                        )
                        results.append(persisted or result)
                        job_store.update(self.job_id, items=results)
            final_control = job_store.control(self.job_id)
            if final_control.get("stop_all_requested"):
                job_store.update(self.job_id, status="stopped", analysis_status="stopped", items=results)
                job_store.log(self.job_id, "继续分析已停止")
            elif final_control.get("analysis_paused"):
                job_store.update(self.job_id, status="analysis_paused", analysis_status="paused", items=results)
            elif final_control.get("analysis_stop_requested"):
                reset_count = self.ingestion.reset_analyzing_for_task(self.job_id)
                job_store.update(self.job_id, status="analysis_stopped", analysis_status="stopped", items=results)
                suffix = f"，{reset_count} 条处理中内容已回到待分析" if reset_count else ""
                job_store.log(self.job_id, f"继续分析已停止，可再次继续分析{suffix}")
            else:
                stats = self.ingestion.stats_for_task(self.job_id)
                analysis_status = (
                    "partial"
                    if stats.get("failed_analysis_count", 0) > 0
                    else "pending"
                    if stats.get("queued_analysis_count", 0) > 0 or stats.get("analyzing_count", 0) > 0
                    else "completed"
                )
                crawl_status = str((job_store.get(self.job_id) or job).get("crawl_status") or "pending")
                overall_status = (
                    "completed"
                    if crawl_status in {"completed", "skipped"} or (
                        final_control.get("collection_finalized") and crawl_status == "stopped"
                    )
                    else "crawl_paused"
                    if crawl_status in {"paused", "stopped"}
                    else "interrupted"
                    if crawl_status in {"interrupted", "failed"}
                    else "running"
                )
                recovery_summary = self._collection_recovery_summary(job_store) if overall_status == 'completed' else None
                job_store.update(
                    self.job_id,
                    **({'collection_recovery': recovery_summary} if recovery_summary is not None else {}),
                    status=overall_status,
                    crawl_status=crawl_status,
                    analysis_status=analysis_status,
                    items=results,
                )
                job_store.log(self.job_id, "继续分析完成")
        except RecoveryDeferred:
            # Retain progress and the caller's command/claim recovery contract.
            raise
        except CollectionRouteError as exc:
            self._record_route_block(exc)
            raise
        except (InvestigationCreationError, RecoveryWaitExhausted, AnalysisPersistenceError, InterruptedError):
            raise
        except Exception as exc:
            job_store.update(self.job_id, status="failed", analysis_status="failed", error=str(exc))
            job_store.log(
                self.job_id,
                f"继续分析失败：{exc}",
                level="error",
                reason=str(exc),
                error_code="resume_analysis_failed",
                retryable=True,
                action="retry_resume_analysis",
            )

    def run_local_video(self, video_path: Path, title: str = "", desc: str = "") -> None:
        try:
            job_store.update(self.job_id, status="running")
            job_store.log(self.job_id, "开始本地视频审核任务")
            job = job_store.get(self.job_id) or {}
            self.audit_config_revision_id = str(job.get("current_audit_config_revision_id") or "")
            self.rule_snapshot = self._rule_snapshot_from_source(job)
            self._set_prompt_context(self._prompt_category_from_source(job), self._prompt_profile_from_source(job))
            subject = AuditSubject(
                platform="local",
                note_id=video_path.stem,
                url="",
                title=title or video_path.name,
                desc=desc,
                author={},
                image_urls=[],
                video_urls=[],
                comments=[],
                local_image_paths=[],
                local_video_paths=[str(video_path)],
            )
            self._begin_subject_audit()
            result = self._analyze_subject(subject)
            result_path = self._write_result_json(subject.note_id, result)
            persisted = self._persist_audit_result(
                platform="local",
                content_key=subject.note_id,
                result=result,
                result_path=result_path,
            )
            job_store.update(
                self.job_id,
                status="completed",
                crawl_status="skipped",
                analysis_status="completed",
                items=[persisted or result],
            )
            job_store.log(self.job_id, "本地视频审核任务完成")
        except Exception as exc:
            job_store.update(self.job_id, status="failed", error=str(exc))
            job_store.log(
                self.job_id,
                f"本地视频审核任务失败：{exc}",
                level="error",
                reason=str(exc),
                error_code="local_video_audit_failed",
                retryable=False,
                action="inspect_input_and_retry",
            )

    @_geographic_commit
    def _persist_audit_result(
        self,
        *,
        platform: str,
        content_key: str,
        result: dict,
        result_path: Path,
        content_id: int | None = None,
    ) -> dict:
        result = dict(result)
        if self.audit_config_revision_id:
            result["audit_config_revision_id"] = self.audit_config_revision_id
        result["evidence_groups"] = build_evidence_groups(result)
        return self.audit_results.upsert_result(
            job_id=self.job_id,
            platform=platform,
            content_key=content_key or str(result.get("note_id") or ""),
            result=result,
            result_path=str(result_path),
            content_id=content_id,
            model_text=str(
                (result.get("model_provenance") or {}).get("model")
                or settings.qwen_text_model
            ),
            prompt_version=str(result.get("prompt_version") or ""),
            audit_config_revision_id=self.audit_config_revision_id,
        )

    @staticmethod
    def _prompt_category_from_source(source) -> str:
        lexicon_category = ""
        if isinstance(source, dict):
            lexicon_category = str(source.get("lexicon_category") or "")
        else:
            lexicon_category = str(getattr(source, "lexicon_category", "") or "")
        if lexicon_category:
            return lexicon_category
        return "soft"

    @staticmethod
    def _prompt_profile_from_source(source) -> dict:
        profile = source.get("prompt_profile_snapshot") if isinstance(source, dict) else getattr(source, "prompt_profile_snapshot", None)
        return profile if isinstance(profile, dict) else {}

    @staticmethod
    def _rule_snapshot_from_source(source) -> dict:
        snapshot = source.get("rule_snapshot") if isinstance(source, dict) else getattr(source, "rule_snapshot", None)
        return snapshot if isinstance(snapshot, dict) else {}

    def _set_prompt_context(self, category: str | None, prompt_profile: dict | None = None) -> None:
        self.prompt_profile_snapshot = prompt_profile if isinstance(prompt_profile, dict) else {}
        self.prompt_set = get_prompt_set(category, prompt_profile=prompt_profile)
        job_store.log(
            self.job_id,
            f"使用审核 Prompt：{self.prompt_set.category} · {self.prompt_set.prompt_version}",
        )

    def _active_libraries(self) -> list[dict]:
        profile = getattr(self, "prompt_profile_snapshot", {}) or {}
        libraries = profile.get("libraries") if isinstance(profile, dict) else None
        if isinstance(libraries, list) and libraries:
            return [dict(item) for item in libraries if isinstance(item, dict)]

        library_ids = []
        if isinstance(profile, dict):
            library_ids.extend(str(item or "").strip() for item in profile.get("library_ids") or [])
        for rule in self._active_scoring_rules():
            library_id = str(rule.get("library_id") or "").strip()
            if library_id:
                library_ids.append(library_id)
        category = getattr(getattr(self, "prompt_set", None), "category", "")
        if category:
            library_ids.append(str(category))

        out = []
        seen = set()
        for library_id in library_ids:
            if not library_id or library_id in seen:
                continue
            seen.add(library_id)
            package = get_default_knowledge_package(library_id)
            if package:
                out.append(package)
        if out:
            return out

        audit_goal = str(profile.get("audit_goal") or category or "内容风险") if isinstance(profile, dict) else "内容风险"
        return [{
            "id": str(category or "custom"),
            "title": audit_goal,
            "version": str(profile.get("prompt_version") or profile.get("version") or "") if isinstance(profile, dict) else "",
            "audit_goal": audit_goal,
            "output_labels": [audit_goal],
            "risk_definition": {"included": [audit_goal], "excluded": []},
            "risk_patterns": {},
            "modality_guidance": {
                "text": f"关注与{audit_goal}相关的明确风险意图和上下文。",
                "ocr": f"关注画面文字中与{audit_goal}相关的明确风险线索。",
                "asr": f"关注语音转写中与{audit_goal}相关的明确风险线索。",
                "vision": f"关注画面中与{audit_goal}相关的明确风险对象和行为。",
                "comment": f"关注评论中与{audit_goal}相关的明确风险表达。",
            },
            "keywords": {},
            "evidence_rules": [],
            "exemption_rules": [],
        }]

    def _is_ruleset_v2(self) -> bool:
        snapshot = getattr(self, "rule_snapshot", {}) or {}
        try:
            return int(snapshot.get("schema_version") or 0) == 2
        except (TypeError, ValueError):
            return False

    def _stage_rule_ids(self, stage: str) -> set[str]:
        if not self._is_ruleset_v2():
            return set()
        routes = self.rule_snapshot.get("stage_routes") or {}
        values = routes.get(stage) if isinstance(routes, dict) else []
        return {str(value) for value in (values or []) if str(value).strip()}

    def _normalize_stage_rule_id(self, value, stage: str) -> str:
        rule_id = str(value or "").strip()
        if not self._is_ruleset_v2():
            return rule_id
        return rule_id if rule_id in self._stage_rule_ids(stage) else ""

    def _filter_stage_risk_items(self, values, stage: str) -> list[dict]:
        items = [dict(item) for item in (values or []) if isinstance(item, dict)]
        if not self._is_ruleset_v2():
            return items
        output = []
        for item in items:
            rule_id = self._normalize_stage_rule_id(
                item.get("rule_id") or item.get("id"),
                stage,
            )
            if not rule_id:
                raise FusionAuditContractError(
                    f"{stage} non-none result has an invalid rule_id"
                )
            item["rule_id"] = rule_id
            level_field = "severity" if stage == "image_evidence" else "risk_level"
            item[level_field] = self._strict_v2_risk_level(
                item.get(level_field),
                field=f"{stage}.{level_field}",
                allow_none=False,
            )
            matched_exemption_ids = self._normalize_matched_exemption_ids(
                rule_id,
                item.get("matched_exemption_ids"),
            )
            if matched_exemption_ids:
                continue
            item.pop("matched_exemption_ids", None)
            output.append(item)
        return output

    def _matched_stage_exemption_ids(self, values, stage: str) -> list[str]:
        if not self._is_ruleset_v2():
            return []
        output: list[str] = []
        for item in values or []:
            if not isinstance(item, dict):
                continue
            rule_id = self._normalize_stage_rule_id(
                item.get("rule_id") or item.get("id"),
                stage,
            )
            if not rule_id:
                continue
            for exemption_id in self._normalize_matched_exemption_ids(
                rule_id,
                item.get("matched_exemption_ids"),
            ):
                if exemption_id not in output:
                    output.append(exemption_id)
        return output

    def _normalize_matched_exemption_ids(self, rule_id: str, values) -> list[str]:
        if not self._is_ruleset_v2():
            return []
        if isinstance(values, str):
            values = [values]
        allowed = {
            str(item.get("exemption_id") or "")
            for item in self.rule_snapshot.get("general_exemptions") or []
            if isinstance(item, dict) and item.get("exemption_id")
        }
        for rule in self.rule_snapshot.get("decision_rules") or []:
            if not isinstance(rule, dict) or str(rule.get("rule_id") or "") != rule_id:
                continue
            allowed.update(
                str(item.get("exemption_id") or "")
                for item in rule.get("rule_exemptions") or []
                if isinstance(item, dict) and item.get("exemption_id")
            )
            break
        output = []
        for value in values or []:
            exemption_id = str(value or "").strip()
            if exemption_id in allowed and exemption_id not in output:
                output.append(exemption_id)
        return output

    def _active_library_policies(self, modalities: list[str]) -> list[dict]:
        policies = [
            compact_library_policy(library, modalities=modalities)
            for library in self._active_libraries()
        ]
        return [policy for policy in policies if policy.get("id") or policy.get("title")]

    def _library_policy_by_id(self, library_id: str) -> dict:
        target = str(library_id or "").strip()
        for policy in self._active_library_policies(["text", "ocr", "asr", "vision", "comment"]):
            if str(policy.get("id") or "").strip() == target:
                return policy
        return {}

    @staticmethod
    def _analysis_media_scope() -> str:
        scope = str(settings.analysis_media_scope or "all").strip().lower().replace("-", "_")
        if scope in {"image", "images", "image_only", "image_text", "image_text_only", "photo", "photos"}:
            return "image_text"
        return "all"

    def _should_analyze_subject(self, subject: AuditSubject) -> bool:
        if getattr(self, "_upload_manifest", None) and subject.platform == "local":
            return True
        if self._analysis_media_scope() != "image_text":
            return True
        if getattr(self, "_geographic_entry", False) and getattr(self, "_geographic_collect_media", True):
            _, refs = self.ingestion.validated_selection_for_task(self.job_id)
            source = next((ref["item"] for ref in refs if ref["platform"] == subject.platform
                           and ref["content_key"] == subject.note_id), {})
            if self._video_urls(source, subject.platform):
                return False
        has_image = bool(subject.local_image_paths or subject.image_urls)
        has_video = bool(subject.local_video_paths or subject.video_urls)
        return has_image and not has_video

    def _filter_subjects_for_analysis(
        self,
        platform: str,
        subjects: list[AuditSubject],
        refs_by_key: dict[str, dict],
    ) -> list[AuditSubject]:
        if self._analysis_media_scope() != "image_text":
            return subjects
        kept: list[AuditSubject] = []
        skipped = 0
        for subject in subjects:
            if self._should_analyze_subject(subject):
                kept.append(subject)
                continue
            skipped += 1
            self._mark_subject_skipped(platform, self._subject_content_key(subject, refs_by_key), subject)
        if skipped:
            job_store.log(self.job_id, f"分析范围过滤：跳过非图文内容 {skipped} 条")
        return kept

    def _triage_engine_instance(self) -> TriageEngine:
        engine = getattr(self, "_triage_engine", None)
        if engine is None:
            engine = TriageEngine(LexiconStore(), self.qwen, model=settings.triage_model,
                                  max_comments=settings.triage_candidate_comments,
                                  request_timeout=settings.triage_request_timeout,
                                  max_followers_personal_verified=settings.triage_max_followers_personal_verified,
                                  max_followers_unverified=settings.triage_max_followers_unverified,
                                  official_verify_patterns=settings.triage_official_verify_patterns,
                                  rule_score_high=settings.triage_rule_score_high,
                                  rule_score_medium=settings.triage_rule_score_medium,
                                  rule_score_low=settings.triage_rule_score_low,
                                  rule_score_cap=settings.triage_rule_score_cap)
            self._triage_engine = engine
        return engine

    @staticmethod
    def _keyword_slug(index: int, keyword: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in keyword)[:40] or "kw"
        return f"{index:02d}-{safe}"

    def _log_slow_mode(self, account: dict | None) -> None:
        if account and account_in_slow_mode(account):
            name = account.get("display_name") or account.get("id")
            job_store.log(self.job_id, f"账号 {name} 处于慢速模式（新登录/刚解除风控）")

    def _accounts_reserved_for_waiting_tasks(self) -> int:
        """One idle account per other queued task that is waiting for an account."""
        execution = getattr(self, "_admission_execution", None)
        if not execution:
            return 0
        admission_store, task_id, _token = execution
        with admission_store.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM task_admissions WHERE state='RESERVED' "
                "AND waiting_reason='account_busy' AND decision<>'CANCELLED' AND task_id<>?",
                (task_id,),
            ).fetchone()
        return int(row[0] or 0)

    def _triage_account_rotation(self, platform: str, primary: dict | None, primary_auth,
                                 leases: ExitStack) -> list[dict]:
        """The leased account plus idle permitted accounts, leased on ``leases`` until the sweep ends."""
        from backend.task_admission.resources import account_lease
        primary_id = str((primary or {}).get("id") or "")
        rotation = [{"id": primary_id, "display_name": str((primary or {}).get("display_name") or primary_id),
                     "auth_state": primary_auth, "proxy_id": (primary or {}).get("proxy_id")}]
        if str(getattr(settings, "crawler_proxy_trial_id", "") or os.environ.get("MEDIACRAWLER_PROXY_TRIAL_ID", "")).strip():
            return rotation
        wanted = max(1, int(settings.triage_accounts_per_task)) - 1
        # Only Douyin profiles are account-bound; other platforms share one browser lease.
        if not primary_id or wanted <= 0 or platform != "dy":
            return rotation
        reserve = self._accounts_reserved_for_waiting_tasks()
        allowed = _authorized_crawler_account_ids(self.job_id)
        # Lease at most what we may keep plus the reserve, then hand the reserve back.
        acquired: list[tuple[dict, ExitStack]] = []
        try:
            for account in crawler_account_store.available_accounts(platform, exclude_ids=(primary_id,)):
                if len(acquired) >= wanted + reserve:
                    break
                if allowed is not None and account["id"] not in allowed:
                    continue
                lease = ExitStack()
                acquired.append((account, lease))
                if not lease.enter_context(account_lease(platform, account["id"])):
                    acquired.pop()[1].close()
                    continue
                # Recheck after lease acquisition; login/maintenance may have changed it.
                if account["id"] not in {item["id"] for item in crawler_account_store.available_accounts(platform)}:
                    acquired.pop()[1].close()
                    continue
        except BaseException:
            for _account, lease in reversed(acquired):     # LIFO: leases share a context stack
                lease.close()
            raise
        keep = max(0, min(wanted, len(acquired) - reserve))
        for _account, lease in reversed(acquired[keep:]):      # LIFO: leases share a context stack
            lease.close()
        for _account, lease in acquired[:keep]:
            leases.enter_context(lease.pop_all())
        for account, _lease in acquired[:keep]:
            try:
                auth_state = auth_state_cipher.decrypt(crawler_account_store.get_auth_state_ciphertext(account["id"]))
            except Exception as exc:
                crawler_account_store.mark_expired(account["id"], str(exc))
                continue
            self._log_slow_mode(account)
            rotation.append({"id": account["id"], "display_name": str(account.get("display_name") or account["id"]),
                             "auth_state": auth_state, "proxy_id": account.get("proxy_id")})
        job_store.log(self.job_id, "本任务轮换账号：" + "、".join(item["display_name"] for item in rotation))
        return rotation

    def _retire_rotation_account(self, account: dict, exc: Exception) -> None:
        """Cool down (verification) or expire (auth) an account that leaves this task's rotation."""
        account_id = account["id"]
        name = account.get("display_name") or account_id
        if isinstance(exc, CrawlerVerificationError):
            if not getattr(exc, 'account_risk_recorded', False):
                seconds = AccountRotationManager(crawler_account_store, auth_state_cipher).cool_down_after_risk(account_id)
            else:
                seconds = risk_cooldown_seconds((crawler_account_store.get(account_id) or {}).get('risk_count', 1))
            job_store.log(self.job_id, f"账号 {name} 触发平台验证，退出本任务轮换")
            job_store.log(self.job_id, f"账号 {name} 冷却 {int(seconds // 60)} 分钟")
        else:
            crawler_account_store.mark_expired(account_id, str(exc))
            job_store.log(self.job_id, f"账号 {name} 登录态已失效，退出本任务轮换")
        exc.account_risk_recorded = True

    def _run_creator_with_recovery(self, *, save_root, recovery_runner, recovery_contract,
                                   committed_ids, checkpoint, target, commit_page,
                                   content_callback, refresh_committed, stop_checker):
        """Read frozen pages and reuse detail recovery; commit only outside READs."""
        contract, runner = recovery_contract, recovery_runner
        creator_id = contract['creator_id']
        pages, creators = {}, []
        for work_id, descriptor, output in runner.completed_reads('creator'):
            cursor = descriptor.get('cursor')
            if (not isinstance(cursor, str) or descriptor != dict(
                    creator_id=creator_id, cursor=cursor, configuration=contract)
                    or work_id != 'creator:page:' + hashlib.sha256(cursor.encode()).hexdigest()):
                raise CrawlerCollectionIncompleteError('主页列表快照与冻结目标不一致')
            pages[cursor] = MediaCrawlerAdapter.validate_creator_page(output.creator_page, creator_id, cursor)
            if cursor == '':
                creators = output.creators

        # Reconstruct the committed prefix from verified READ artifacts. Neither
        # a restart nor a new account resets the page/no-progress bounds.
        cursor, visited, seen_ids, no_progress = '', set(), set(), 0
        resume_cursor = checkpoint.get('cursor', '')

        def account_page(page):
            nonlocal no_progress
            if page['cursor'] in visited or len(visited) >= contract['page_limit']:
                raise CrawlerCollectionIncompleteError('主页分页循环或已达到分页预算')
            visited.add(page['cursor'])
            new_ids = set(page['ids']) - seen_ids
            no_progress = 0 if new_ids else no_progress + 1
            seen_ids.update(page['ids'])
            if not page['exhausted'] and (page['next_cursor'] in visited
                    or no_progress >= contract['no_progress_page_limit']):
                raise CrawlerCollectionIncompleteError('主页分页未取得新作品，已保留断点')

        while cursor != resume_cursor:
            page = pages.get(cursor)
            if page is None or page['exhausted']:
                raise CrawlerCollectionIncompleteError('主页断点缺少对应的已确认列表页')
            account_page(page)
            cursor = page['next_cursor']
        refresh_committed()
        command = []
        while not checkpoint.get('exhausted'):
            # A completed quota can still owe this confirmed page's checkpoint.
            # Replay that page for delivery reconciliation, but never fetch more.
            if len(committed_ids) >= target and cursor not in pages:
                break
            runner.check()
            if stop_checker and stop_checker():
                raise CollectionRouteError('SUPPLEMENT_DEFERRED')
            if len(visited) >= contract['page_limit']:
                raise CrawlerCollectionIncompleteError('主页已达到分页预算，已保留断点')
            descriptor = dict(creator_id=creator_id, cursor=cursor, configuration=contract)

            def read(claimed, route, directory):
                return self.crawler.run_creator(platform='dy', creator_id=contract['creator_url'],
                    max_notes=contract['max_total_notes'], max_comments=0, max_concurrency=1,
                    max_items_per_minute=contract['max_items_per_minute'], get_sub_comment=False,
                    collect_comments=False, collect_media=False, save_root=directory,
                    resume_cursor=cursor, stream_items=False, content_callback=None,
                    stop_checker=stop_checker, account_id=claimed.account['id'],
                    auth_state=claimed.auth_state, route_context=route)

            output = runner.read('creator:page:' + hashlib.sha256(cursor.encode()).hexdigest(),
                                 'creator', descriptor, read)
            if output.platform != 'dy' or output.contents or output.comments:
                raise CrawlerCollectionIncompleteError('主页列表读取包含非列表内容')
            page = MediaCrawlerAdapter.validate_creator_page(output.creator_page, creator_id, cursor)
            if cursor == '':
                creators = output.creators
            account_page(page)
            command = output.command
            for key in page['ids']:
                refresh_committed()
                if key in committed_ids:
                    continue
                if len(committed_ids) >= target:
                    break
                runner.check()
                if stop_checker and stop_checker():
                    raise CollectionRouteError('SUPPLEMENT_DEFERRED')
                detail = self._read_detail_with_recovery('dy', key,
                    recovery_runner=runner, work_id='creator:detail:' + key,
                    descriptor=dict(creator_id=creator_id, content_key=key, configuration=contract),
                    job_crawl_dir=save_root, source_keyword='', max_comments=contract['detail_comments'],
                    max_concurrency=contract['crawler_concurrency'],
                    max_items_per_minute=contract['max_items_per_minute'],
                    get_sub_comment=contract['get_sub_comment'], collect_comments=contract['collect_comments'],
                    collect_media=contract['collect_media'], save_root=save_root,
                    progress_callback=None, stop_checker=stop_checker, started_callback=None)
                # Detail identities and media readiness are already checked by
                # the shared helper. Delivery has its own idempotent DB boundary.
                if len(detail.contents) != 1 or content_identity(detail.contents[0], 'dy') != key:
                    raise CrawlerCollectionIncompleteError('主页作品详情与已确认列表不一致')
                runner.check()
                if stop_checker and stop_checker():
                    raise CollectionRouteError('SUPPLEMENT_DEFERRED')
                try:
                    content_callback(detail.contents, detail.comments)
                    refresh_committed()
                except Exception as error:
                    runner.check()
                    raise RecoveryDeferred('creator_delivery_reconciliation_required') from error
                if key not in committed_ids:
                    raise RecoveryDeferred('creator_delivery_reconciliation_required')
                command = detail.command
            if not set(page['ids']).issubset(committed_ids):
                break  # Quota ended inside this page; do not skip its remainder.
            runner.check()
            if stop_checker and stop_checker():
                raise CollectionRouteError('SUPPLEMENT_DEFERRED')
            try:
                commit_page(page['next_cursor'], page['exhausted'])
            except Exception as error:
                runner.check()
                raise RecoveryDeferred('creator_delivery_reconciliation_required') from error
            if page['exhausted']:
                break
            cursor = page['next_cursor']
        return CrawlOutput('dy', [], [], save_root, creators=creators, command=command)

    def _read_detail_with_recovery(self, platform, content_key, *, recovery_runner,
                                   work_id, descriptor, job_crawl_dir, validate_output=None, **kwargs):
        """Read and prepare within the existing route; validation False skips preparation.

        A caller rejecting a successfully read work must still reject it after
        read returns, including replay. Actual preparation errors remain pending.
        """
        if recovery_runner is None:
            raise RecoveryDeferred('single_post_recovery_not_enabled')
        keyword = kwargs['source_keyword']
        attempt_count = 0

        def read(claimed, route, directory):
            nonlocal attempt_count
            attempt_count += 1
            if kwargs.get('status_callback'):
                kwargs['status_callback'](f"单帖采集：开始本轮第 {attempt_count} 次详情采集尝试")
            output = self.crawler.run_detail(platform, content_key, **{**kwargs,
                'save_root': directory, 'account_id': claimed.account['id'],
                'auth_state': claimed.auth_state, 'route_context': route,
                'stream_items': False, 'content_callback': None})
            if output.contents and (len(output.contents) != 1
                    or content_identity(output.contents[0], platform) != content_key
                    or output.contents[0].get('source_keyword') != keyword):
                raise CrawlerCollectionIncompleteError('精采结果与请求不一致，需核对原操作')
            return output

        def prepare(output, route, directory):
            if output.contents:
                if validate_output is not None and validate_output(output) is False:
                    return
                self._prepare_triage_delivery(output, root=job_crawl_dir, save_root=directory,
                    collect_media=bool(kwargs['collect_media']), route=route,
                    stop_checker=kwargs.get('stop_checker'))

        return recovery_runner.read(work_id, 'detail', descriptor, read, prepare)

    def _validate_single_post_output(self, output, content_key, collect_comments):
        if (output.platform != 'dy' or len(output.contents) != 1
                or content_identity(output.contents[0], 'dy') != content_key
                or output.contents[0].get('source_keyword') != ''):
            raise CrawlerCollectionIncompleteError('单帖详情未完整返回指定作品，需核对原操作')
        if ((not collect_comments and output.comments) or any(
                comment_content_identity(comment, 'dy') != content_key for comment in output.comments)):
            raise CrawlerCollectionIncompleteError('单帖评论与本次采集目标或范围不一致')

    def _single_post_video_error(self, item):
        kind = str(item.get('aweme_type') if item.get('aweme_type') is not None else '').strip()
        if kind == '68' or self._is_douyin_image_note(item) or str(item.get('note_download_url') or '').strip():
            return '目标作品为图文或类型证据冲突，不能作为单条视频调查'
        # The producer's video_download_url comes from video.play_addr, not its
        # cover/music fields. Unknown types remain unverified, even with media off.
        if kind != '0' or not self._video_urls(item, 'dy'):
            return '目标作品的视频类型或播放元数据不足，未确认是可审核视频'
        return ''

    def _run_single_post(self, *, request, save_root, recovery_runner, recovery_contract,
                         stop_checker, started_callback, progress_callback):
        """Collect the frozen target through the shared runner; never search or skip old audits."""
        if recovery_runner is None:
            raise RecoveryDeferred('single_post_recovery_not_enabled')
        from .creator_url import validate_post_url
        post_url = validate_post_url(request.platform, request.post_url)
        content_key = post_url.rsplit('/', 1)[-1]
        if (post_url != request.post_url or request.crawl_mode != 'detail'
                or any(getattr(request, key) != 1 for key in ('max_notes', 'max_total_notes', 'analyze_limit'))):
            raise ValueError('single-post frozen target or limits changed')
        expected = dict(platform='dy', crawl_mode='detail', post_url=post_url,
            content_key=content_key, max_total_notes=1, detail_comments=request.max_comments,
            collect_comments=request.collect_comments, collect_media=request.collect_media,
            get_sub_comment=request.get_sub_comment, crawler_concurrency=request.max_concurrency,
            max_items_per_minute=request.max_items_per_minute)
        if any(recovery_contract.get(key) != value for key, value in expected.items()):
            raise ValueError('single-post frozen recovery contract changed')
        def prepare_supported_video(output):
            self._validate_single_post_output(output, content_key, request.collect_comments)
            # A complete non-video READ is known, not an unknown media operation.
            # Settle it normally, then reject below without preparing or delivering.
            return not self._single_post_video_error(output.contents[0])
        descriptor = dict(platform='dy', crawl_mode='detail', content_key=content_key,
                          configuration=recovery_contract)

        def log_status(message):
            # Observability must not change a READ outcome or spend recovery budget.
            try:
                job_store.log(self.job_id, message, stage='crawl')
            except Exception:
                pass

        output = self._read_detail_with_recovery('dy', content_key,
            recovery_runner=recovery_runner, work_id='single-post:detail:' + content_key,
            descriptor=descriptor, job_crawl_dir=save_root, validate_output=prepare_supported_video,
            source_keyword='', max_comments=request.max_comments, max_concurrency=request.max_concurrency,
            max_items_per_minute=request.max_items_per_minute, get_sub_comment=request.get_sub_comment,
            collect_comments=request.collect_comments, collect_media=request.collect_media,
            save_root=save_root, progress_callback=None, stop_checker=stop_checker,
            started_callback=started_callback, status_callback=log_status)
        # Includes reused authoritative receipts; never trust an unbound intermediate file.
        self._validate_single_post_output(output, content_key, request.collect_comments)
        video_error = self._single_post_video_error(output.contents[0])
        if video_error:
            raise CrawlerCollectionIncompleteError(video_error)
        from .geographic_media import TriageMediaReadiness
        TriageMediaReadiness.validate_item_binding(output.contents[0], self.job_id, 'dy', content_key)
        if stop_checker and stop_checker():
            raise RecoveryDeferred('collection_stop_requested')
        comment_summary = f"本次取得 {len(output.comments)} 条评论" if request.collect_comments else "本次未启用评论采集"
        log_status(f"单帖采集及证据校验完成：1 条作品，{comment_summary}；等待后续审核")
        if progress_callback:
            progress_callback(1, 1)
        return output

    def _run_triaged_search(self, *, request, save_root: Path, start_page: int, max_total_notes: int,
                            crawler_concurrency: int,
                            account_auth_state, crawler_account_id: str, content_callback, stream_items: bool,
                            stop_checker, started_callback, progress_callback, rotation: list[dict] | None = None,
                            recovery_runner=None, recovery_progress=None, recovery_contract=None):
        """Per keyword: text-only candidates → score → pick up to max_notes → detail collect into save_root."""
        from backend.investigation_creation.execution_health import commit_guard
        if recovery_runner is not None:
            from types import SimpleNamespace
            frozen = recovery_contract
            request = SimpleNamespace(**{**vars(request), **{
                key: frozen[key] for key in ('collect_comments', 'collect_media', 'get_sub_comment',
                    'max_items_per_minute', 'search_sort', 'library_ids', 'lexicon_category',
                    'prompt_profile_snapshot')},
                'keyword': ','.join(frozen['terms']), 'max_notes': frozen['per_keyword'],
                'max_comments': frozen['detail_comments'], 'platform': 'dy'})
        platform = str(getattr(request, "platform", "") or "")
        terms = list(dict.fromkeys(t.strip() for t in str(getattr(request, "keyword", "") or "").split(",") if t.strip()))
        if not terms:
            raise ValueError("at least one search keyword is required")
        if recovery_runner and getattr(self, '_triage_engine', None) is None:
            self._triage_engine = TriageEngine(LexiconStore(), self.qwen, **recovery_contract['scoring_settings'])
        engine = self._triage_engine_instance()
        library_ids = [str(x).strip() for x in (getattr(request, "library_ids", None) or []) if str(x).strip()]
        category = str(getattr(request, "lexicon_category", "") or "").strip()
        # 规则层加载本任务全部词库的词，与搜索词来源（关键词/词库）无关：显式关键词任务也可能配了
        # library_ids，只按 keyword_source 过滤会让它们的规则层完全没有可匹配的条目。
        lexicon_terms = engine.terms_for(library_ids or ([category] if category else []))
        # 模型层的判定口径来自任务分类的判定规则（审核目标、证据规则），与黑话库一起构成初筛的两份数据
        profile_snapshot = getattr(request, "prompt_profile_snapshot", None)
        rules = dict(profile_snapshot) if isinstance(profile_snapshot, dict) else {}
        job_store.log(self.job_id, f"初筛判定规则：{rules.get('prompt_version') or '未提供'}")
        mode = recovery_contract['mode'] if recovery_runner else str(getattr(settings, "triage_mode", "off") or "off")
        # 每词进精审的条数取冻结快照：新任务固定为 1（每词 10 选 1），旧快照按确认时的值续跑；
        # 候选评论受评论开关与每帖评论上限约束；候选只用于挑选，不入库、不计入条数
        per_keyword = max(1, int(getattr(request, "max_notes", 1) or 1))
        candidate_count = recovery_contract['candidate_count'] if recovery_runner else max(settings.triage_candidates_per_keyword, per_keyword)
        collect_comments = bool(getattr(request, "collect_comments", True))
        comment_limit = int(getattr(request, "max_comments", 0) or 0)
        candidate_comments = (recovery_contract['candidate_comments'] if recovery_runner else
            min(settings.triage_candidate_comments, comment_limit) if collect_comments else 0)
        detail_comments = getattr(request, "max_comments", 300)
        detail_comments = 300 if detail_comments is None else int(detail_comments)
        # 切换账号后 save_root 是 crawler/rotation-<账号>，证据要从整个任务的采集目录回读
        job_crawl_dir = save_root.parent if save_root.name.startswith("rotation-") else save_root
        failure_path = job_crawl_dir / "keyword_failures.json"
        keyword_failures = json.loads(failure_path.read_text(encoding="utf-8")) if failure_path.exists() else {}

        def persist_keyword_failures() -> None:
            failure_path.parent.mkdir(parents=True, exist_ok=True)
            self._write_execution_json(failure_path, keyword_failures)

        prepared_items: dict[str, dict] = {}
        prepared_comments: dict[str, list[dict]] = {}
        selected_by_key: dict[str, str] = {} if recovery_runner else load_collected_selections(job_crawl_dir)
        legacy_words = set() if recovery_runner else legacy_collected_keywords(job_crawl_dir)
        restored_states = ({word: recovery_progress.load_keyword(index, word)
                            for index, word in enumerate(terms, start=1)} if recovery_runner else {})

        def restored_details():
            if recovery_runner:
                for _work, descriptor, output in recovery_runner.completed_reads('detail'):
                    if not output.contents:
                        continue
                    if (len(output.contents) != 1
                            or content_identity(output.contents[0], platform) != descriptor['content_key']
                            or output.contents[0].get('source_keyword') != descriptor['keyword']):
                        raise CrawlerCollectionIncompleteError('恢复结果与原始精采请求不一致')
                    yield dict(contents=output.contents, comments=output.comments,
                               creators=output.creators, attempt_root=str(output.output_dir)), None
            else:
                for receipt in sorted(job_crawl_dir.glob(f"**/{PLATFORM_DATA_DIRS[platform]}/detail_completed/*.json")):
                    yield json.loads(receipt.read_text(encoding='utf-8')), receipt
        # A crash can occur after a complete snapshot is published but before the
        # callback/keyword marker. Recover the complete payload, not the attempt's
        # intermediate files. Existing task rows must agree; never silently bless
        # old zero-comment audits as complete.
        for payload, receipt in restored_details():
            item = payload["contents"][0]
            word = str(item.get("source_keyword") or "")
            key = content_identity(item, platform)
            if word not in terms or not key:
                continue
            refs = self.ingestion.validated_refs_for_task(self.job_id)
            existing = next((ref for ref in refs if str(ref.get("content_key")) == key), None)
            if existing is not None and existing.get("comments", []) != payload["comments"]:
                raise CrawlerCollectionIncompleteError(f"已入库评论与精采完成快照不一致：{key}；需复核后重新审核")
            if recovery_runner:
                prepared_items[key] = item
                prepared_comments[key] = payload['comments']
            if existing is not None and existing.get("analyze_status") in {"completed", "skipped"}:
                selected_by_key[key] = word
                continue
            if platform == "dy" and recovery_runner is None:
                recovered = CrawlOutput(platform, [item], payload["comments"],
                    Path(payload.get("attempt_root") or receipt.parents[2]), creators=payload.get("creators", []))
                try:
                    self._prepare_triage_delivery(recovered, root=job_crawl_dir, save_root=receipt.parents[2],
                        collect_media=bool(getattr(request, "collect_media", True)), route=None, stop_checker=stop_checker)
                except _TriagePreparationStopped:
                    break
                item = recovered.contents[0]
                prepared_items[key] = item
            if content_callback and (existing is None or (platform == "dy"
                    and existing.get("analyze_status") in {"queued", "failed"})):
                content_callback([item], payload["comments"])
            selected_by_key[key] = word

        def picked(word: str) -> list[str]:
            return [key for key, source in selected_by_key.items() if source == word]

        # 旧证据文件没有 collected_keys：那时每词只选一条，标记过就算采完
        done = {word for word in terms if word in legacy_words or len(picked(word)) >= per_keyword
                or (restored_states.get(word) or {}).get('completed')}
        if done:
            job_store.log(self.job_id, f"恢复采集：{len(done)} 个词已在之前的采集中选定，跳过")
        crawler_started = False
        visited = 0
        last_command: list[str] = []
        # 单出口 IP：账号串行轮换，每个词（候选采集 + 该词的精采）只用一个账号
        rotation = list(rotation or [{"id": crawler_account_id, "display_name": crawler_account_id,
                                      "auth_state": account_auth_state}])
        if str(getattr(settings, "crawler_proxy_trial_id", "") or os.environ.get("MEDIACRAWLER_PROXY_TRIAL_ID", "")).strip():
            rotation = rotation[:1]
        primary_account_id = rotation[0]["id"]
        cursor = 0
        marked_used_ids: set[str] = set()
        # 只有真正采集成功过的账号才在任务结束时清零风控计数
        clean_account_ids: set[str] = set()
        # 干净跳过的词：候选采集成功且有打分，没有精采失败的选中，可疑候选要么没有、要么都已被此前任务审核过。
        # 只有全部访问过的词都干净跳过才算「未发现可疑内容」；其中可疑内容此前已审核的词另记
        clean_skipped: set[str] = {word for word, state in restored_states.items() if state and state.get('clean_skipped')}
        previously_audited_terms: set[str] = {word for word, state in restored_states.items() if state and state.get('previously_audited')}
        visited_terms: list[str] = []

        def run_search(**kwargs):
            if recovery_runner is None:
                return self.crawler.run_search(**kwargs)
            keyword = kwargs['keyword']
            descriptor = {'keyword': keyword, 'configuration': recovery_contract}
            def read(claimed, route, directory):
                return self.crawler.run_search(**{**kwargs, 'save_root': directory,
                    'account_id': claimed.account['id'], 'auth_state': claimed.auth_state,
                    'route_context': route})
            return recovery_runner.read('ordinary:search:' + hashlib.sha256(keyword.encode()).hexdigest(),
                'search', descriptor, read)

        def run_detail(*args, **kwargs):
            if recovery_runner is None:
                return self.crawler.run_detail(*args, **kwargs)
            keyword, content_key = kwargs['source_keyword'], args[1]
            descriptor = {'keyword': keyword, 'content_key': content_key, 'configuration': recovery_contract}
            work_id = 'ordinary:detail:' + hashlib.sha256(json.dumps([keyword, content_key]).encode()).hexdigest()
            return self._read_detail_with_recovery(*args, recovery_runner=recovery_runner,
                work_id=work_id, descriptor=descriptor, job_crawl_dir=job_crawl_dir, **kwargs)

        def crawl_keyword(index: int, keyword: str, candidate_root: Path, account: dict, state: dict) -> None:
            """``state`` survives a rotation retry of this keyword: the scored candidates, the compare arm
            and picks whose precise collection hit verification (never picked again for this keyword)."""
            nonlocal crawler_started, last_command
            already = picked(keyword)
            # 上次部分采集过的词只补剩下的名额
            wanted = min(per_keyword - len(already), max_total_notes - len(selected_by_key))
            if account["id"]:
                job_store.log(self.job_id, f"词「{keyword}」使用账号 {account['display_name']}")
            if "ranked" not in state:
                job_store.log(self.job_id, f"初筛候选采集：{keyword}，目标 {candidate_count} 条，选 {wanted} 条")
                with self._route_operation(account["id"]) if platform == "dy" and recovery_runner is None else nullcontext():
                    candidates = run_search(
                        platform=platform, keyword=keyword, start_page=start_page,
                        max_notes=candidate_count, max_total_notes=candidate_count,
                        max_comments=candidate_comments, max_concurrency=crawler_concurrency,
                        max_items_per_minute=int(getattr(request, "max_items_per_minute", 5) or 5),
                        get_sub_comment=False, collect_comments=collect_comments and candidate_comments > 0,
                        collect_media=False, save_root=candidate_root,
                        fetch_author_profile=True,
                        skip_profile_verify_regex="|".join(recovery_contract['official_verify_patterns'] if recovery_runner else settings.triage_official_verify_patterns),
                        stream_items=False, stop_checker=stop_checker, auth_state=account["auth_state"],
                        account_id=account["id"],
                        route_context=getattr(self, "_collection_route_context", None),
                        started_callback=None if crawler_started else started_callback,
                        reusable_content_db=self.ingestion.db_path if platform == "dy" else None,
                        current_task_id=self.job_id,
                        search_sort=str(getattr(request, "search_sort", "general") or "general"),
                    )
                crawler_started = True
                clean_account_ids.add(account["id"])
                comments_by_key: dict[str, list[dict]] = {}
                for comment in candidates.comments:
                    comments_by_key.setdefault(comment_content_identity(comment, platform), []).append(comment)
                scores = []
                for rank, item in enumerate(candidates.contents, start=1):
                    key = content_identity(item, platform)
                    if key:
                        scores.append(engine.score(key, rank, item, comments_by_key.get(key, []), lexicon_terms,
                                                   search_keyword=keyword, rules=rules))
                state["ranked"], state["scored"] = rank_candidates(scores), len(scores)
                # 对照组分组按词固定，换账号重试不重新抽签
                state["strategy"] = "rank1" if mode == "compare" and random.random() < 0.5 else "triage"
                if recovery_runner:
                    state['completed'] = False
                    recovery_progress.save_keyword(index, keyword, state)
            else:
                job_store.log(self.job_id, f"词「{keyword}」沿用已打分的候选重新挑选，排除精采触发验证的 "
                                           f"{'、'.join(sorted(state['failed_picks'])) or '无'}")
            ranked = state["ranked"]
            already_audited = self.ingestion.analyzed_content_keys(platform, [s.content_key for s in ranked])
            exclude = set(selected_by_key) | state["failed_picks"] | already_audited
            strategy = state["strategy"]
            if strategy == "rank1":
                ranked = sorted(ranked, key=lambda s: s.rank)
                picks = [c for c in ranked if c.content_key not in exclude][:wanted]
            else:
                picks = []
                while len(picks) < wanted:
                    selected = select_candidate(ranked, exclude_keys=exclude)
                    if selected is None:
                        break
                    picks.append(selected)
                    exclude.add(selected.content_key)
            with commit_guard(self._execution_health) if recovery_runner else nullcontext():
                write_candidates_file(candidate_root, keyword, ranked, picks, strategy)
                for key in already:     # 重写的候选文件要保留上次已采的条目，否则再续采会重复补
                    mark_candidates_collected(candidate_root, key)
            if not picks:
                positive_keys = {s.content_key for s in ranked if s.score > 0}
                if (state["scored"] > 0 or recovery_runner is not None) and not state["failed_picks"] and positive_keys <= already_audited:
                    clean_skipped.add(keyword)
                    if positive_keys:
                        previously_audited_terms.add(keyword)
                excluded = len(exclude & {s.content_key for s in ranked})
                positive = len(positive_keys)
                discarded = sum(1 for s in ranked if s.band == "discard")
                job_store.log(self.job_id, f"词「{keyword}」跳过：候选 {state['scored']} 条，可疑 {positive} 条，"
                                           f"身份丢弃 {discarded} 条，"
                                           f"排除重复或已审 {excluded} 条，换下一个词")
                return
            # run_detail 内部只会报 1/1，外层进度条要看到"第几个词/共几个词"
            keyword_progress = ((lambda _done, _total, _index=index: progress_callback(_index, len(terms)))
                                if progress_callback else None)
            for selected in picks:
                risk_note = f"，可疑分 {selected.model_risk}" if selected.model_risk is not None else ""
                job_store.log(self.job_id, f"词「{keyword}」选中 {selected.content_key}"
                                           f"（{strategy}，{selected.band}，分 {selected.score}{risk_note}）：{selected.reason}")
                try:
                    with self._route_operation(account["id"]) if platform == "dy" and recovery_runner is None else nullcontext():
                        detail_output = run_detail(
                            platform, selected.content_key, source_keyword=keyword,
                            max_comments=detail_comments, max_concurrency=crawler_concurrency,
                            max_items_per_minute=int(getattr(request, "max_items_per_minute", 5) or 5),
                            get_sub_comment=bool(getattr(request, "get_sub_comment", False)), save_root=save_root,
                            progress_callback=keyword_progress, content_callback=None if platform == "dy" else content_callback, stream_items=stream_items,
                            stop_checker=stop_checker, auth_state=account["auth_state"], started_callback=None,
                            account_id=account["id"], collect_comments=collect_comments,
                            route_context=getattr(self, "_collection_route_context", None),
                            collect_media=bool(getattr(request, "collect_media", True)),
                        )
                        if platform == "dy" and detail_output.contents and recovery_runner is None:
                            self._prepare_triage_delivery(detail_output, root=job_crawl_dir, save_root=save_root,
                                collect_media=bool(getattr(request, "collect_media", True)),
                                route=getattr(self, "_collection_route_context", None), stop_checker=stop_checker)
                    if platform == "dy" and detail_output.contents:
                        prepared_items[selected.content_key] = detail_output.contents[0]
                        prepared_comments[selected.content_key] = detail_output.comments
                        if content_callback:
                            try:
                                content_callback(detail_output.contents, detail_output.comments)
                            except Exception as exc:
                                raise CrawlerCollectionIncompleteError(
                                    f"精采已完成但交付入库失败：{selected.content_key}；完整快照已保留，可恢复"
                                ) from exc
                except (CrawlerVerificationError, CrawlerAuthenticationError):
                    # 换账号重试这个词时不再挑这一条，也不把它记成已选
                    if recovery_runner is None:
                        state["failed_picks"].add(selected.content_key)
                    raise
                except CrawlerMediaDownloadError:
                    state["media_failed_content_id"] = selected.content_key
                    raise
                if detail_output.command:
                    last_command = list(detail_output.command)
                if detail_output.contents:
                    selected_by_key[selected.content_key] = keyword
                    with commit_guard(self._execution_health) if recovery_runner else nullcontext():
                        mark_candidates_collected(candidate_root, selected.content_key)
                    job_store.log(self.job_id, f"精采完成并交付：{selected.content_key}，评论 {len(detail_output.comments)} 条")
                else:
                    job_store.log(self.job_id, f"词「{keyword}」精采未返回内容：{selected.content_key}，本词无产出")

        for index, keyword in enumerate(terms, start=1):
            if stop_checker and stop_checker():
                break
            # 续采或切换账号后重跑：已经精采够每词上限的词不再搜索，避免一个词超出上限（R2/R3）
            already = picked(keyword)
            if keyword in done:
                if recovery_runner:
                    visited_terms.append(keyword)
                    restored = restored_states.get(keyword)
                    if restored and not restored['completed'] and len(already) >= per_keyword:
                        restored['completed'] = True
                        recovery_progress.save_keyword(index, keyword, restored)
                if keyword in keyword_failures:
                    del keyword_failures[keyword]
                    persist_keyword_failures()
                job_store.log(self.job_id, f"词「{keyword}」已选定 {'、'.join(already)}，跳过重复采集")
                continue
            # 本任务采集上限沿用旧路径的 max_total_notes：达到上限就不再搜索后面的词，
            # 避免采到 analyze_limit 之外、永远排队的内容（R8）。
            if len(selected_by_key) >= max_total_notes:
                remaining = [term for term in terms[index - 1:] if term not in done]
                job_store.log(self.job_id,
                              f"已达本任务采集上限 {max_total_notes} 条，以下词未搜索：{', '.join(remaining)}")
                break
            visited += 1
            visited_terms.append(keyword)
            candidate_root = save_root / "candidates" / self._keyword_slug(index, keyword)
            if recovery_runner:
                keyword_state = restored_states.get(keyword) or {'failed_picks': set(), 'completed': False}
                try:
                    crawl_keyword(index, keyword, candidate_root,
                        {'id': '', 'display_name': '', 'auth_state': None}, keyword_state)
                except _TriagePreparationStopped:
                    break
                keyword_state.update(completed=True, clean_skipped=keyword in clean_skipped,
                    previously_audited=keyword in previously_audited_terms)
                recovery_progress.save_keyword(index, keyword, keyword_state)
                if keyword in keyword_failures:
                    del keyword_failures[keyword]
                    persist_keyword_failures()
                continue
            retried = False
            keyword_state: dict = {"failed_picks": set()}
            while True:
                position = cursor % len(rotation)
                account = rotation[position]
                if account["id"] and account["id"] != primary_account_id and account["id"] not in marked_used_ids:
                    crawler_account_store.mark_used(account["id"])
                    marked_used_ids.add(account["id"])
                try:
                    with nullcontext() if platform == "dy" else self._route_operation(account["id"]):
                        crawl_keyword(index, keyword, candidate_root, account, keyword_state)
                    clean_account_ids.add(account["id"])
                    if keyword in keyword_failures:
                        del keyword_failures[keyword]
                        persist_keyword_failures()
                except _TriagePreparationStopped:
                    break
                # 登录态失效可换号重试一次；抖音验证需要人工核验。
                except (CrawlerVerificationError, CrawlerAuthenticationError) as exc:
                    if not account["id"]:
                        raise
                    self._retire_rotation_account(account, exc)
                    if platform == "dy" and isinstance(exc, CrawlerVerificationError):
                        exc.triage_rotation_stop = True
                        raise
                    rotation.pop(position)
                    # Shared egress verification is not bypassed by another bound account.
                    if isinstance(exc, CrawlerVerificationError) and account.get("proxy_id"):
                        rotation[:] = [item for item in rotation if item.get("proxy_id") != account["proxy_id"]]
                    if retried or not rotation:
                        # 外层账号循环不能再换账号重跑同一个词，否则一个高风险词会连累所有空闲账号
                        exc.triage_rotation_stop = True
                        raise
                    retried = True
                    cursor = position
                    retry_with = rotation[cursor % len(rotation)]
                    job_store.log(self.job_id, f"词「{keyword}」改用账号 {retry_with['display_name']} 重试")
                    continue
                except CrawlerMediaDownloadError:
                    # Only a typed, recorded download failure from this detail attempt
                    # is skippable. Callback/DB/integrity errors must still propagate.
                    if "media_failed_content_id" not in keyword_state:
                        raise
                    keyword_failures[keyword] = {
                        "keyword": keyword, "content_id": keyword_state["media_failed_content_id"],
                        "error_code": "crawler_media_download_failed",
                        "reason": "媒体下载未完成，本关键词已跳过；失败记录已保留",
                    }
                    persist_keyword_failures()
                    job_store.log(self.job_id, f"词「{keyword}」媒体下载失败，记录并跳过，继续下一个关键词",
                                  stage="crawl", level="warning", error_code="crawler_media_download_failed")
                except (CrawlerRateLimitError, CrawlerCollectionIncompleteError):
                    raise
                except CollectionRouteError:
                    # Route identity, binding and safety failures stop the sweep.
                    raise
                cursor += 1
                break
        # 本任务里没有触发风控就完成采集的账号，风控计数清零（退出慢速模式）
        if not (stop_checker and stop_checker()):
            for account in rotation:
                if account["id"] in clean_account_ids:
                    stored = crawler_account_store.get(account["id"])
                    if stored and stored.get("risk_count"):
                        if platform != 'dy' or not settings.crawler_safety_enabled:
                            crawler_account_store.reset_risk(account["id"])
        output = (CrawlOutput(platform, list(prepared_items.values()),
                    [comment for comments in prepared_comments.values() for comment in comments], save_root)
                  if recovery_runner else self.crawler._load_platform_output(save_root, platform))
        # 重新读盘拿到的是爬虫原始行：抖音 detail 模式不写 source_keyword，按选中它的词补回（R7）
        output.contents = [prepared_items.get(key, item) | {"source_keyword": selected_by_key[key]} for item in output.contents
                           if (key := content_identity(item, platform)) in selected_by_key]
        output.comments = [comment for comment in output.comments
                           if comment_content_identity(comment, platform) in selected_by_key]
        # 诊断行 "MediaCrawler command:" 读的是 output.command，逐词模式下补上最后一次精采命令
        output.command = last_command or ["triage-select", str(len(terms)), "keywords"]
        if keyword_failures and not selected_by_key and not (stop_checker and stop_checker()):
            raise CrawlerMediaDownloadError(
                "crawler_media_download_failed: 未取得可研判结果，存在媒体下载失败的关键词；可恢复后继续采集"
            )
        job_store.log(self.job_id, f"初筛完成：{visited} 个词，选中 {len(selected_by_key)} 条，本次精采 {len(output.contents)} 条进入精审")
        # 所有词都没有可疑候选：由调用方把任务记为正常结束（不算失败，也不生成报告）
        # 采集失败、精采无产出、候选为 0 的词都不算「无可疑」，仍按原来的 no_valid_content_selected 失败
        self.triage_found_nothing = (
            not selected_by_key
            and bool(visited_terms)
            and all(term in clean_skipped for term in visited_terms)
            and not (stop_checker and stop_checker())
        )
        if self.triage_found_nothing:
            audited = len(previously_audited_terms & set(visited_terms))
            if audited:
                job_store.log(self.job_id, f"未发现新的可疑内容：{len(visited_terms)} 个搜索词无新的可疑候选"
                                           f"（其中 {audited} 个词的可疑内容此前已审核），本任务没有内容进入精审")
            else:
                job_store.log(self.job_id, f"未发现可疑内容：{len(visited_terms)} 个搜索词均无可疑候选，本任务没有内容进入精审")
        return output

    def _mark_subject_skipped(self, platform: str, content_key: str, subject: AuditSubject) -> None:
        if content_key:
            self.ingestion.mark_task_content_status(
                self.job_id,
                platform,
                content_key,
                "skipped",
            )
        job_store.log(
            self.job_id,
            f"跳过非图文内容：{subject.note_id or content_key}（视频只入库，不进入本轮审核）",
        )

    def _ingest_loaded_output(
        self,
        *,
        platform: str,
        contents: list[dict],
        comments: list[dict],
        keyword: str,
        category: str = "",
        media_source_task_id: str | None = None,
    ) -> dict[str, dict]:
        batch_writer = BatchWriter(
            job_id=self.job_id,
            platform=platform,
            keyword=keyword,
            category=category,
            root=settings.outputs_dir / self.job_id,
            batch_size=max(1, len(contents)),
        )
        batch_paths = batch_writer.add(contents, comments)
        batch_paths.extend(batch_writer.flush_due(force=True))
        raw_items_dir = settings.outputs_dir / self.job_id / "raw_items"
        refs_by_key: dict[str, dict] = {}
        ingested_count = 0
        for batch_path in batch_paths:
            refs = self.ingestion.ingest_batch(batch_path, raw_items_dir,
                **({"media_source_task_id": media_source_task_id} if media_source_task_id is not None else {}))
            ingested_count += len(refs)
            for ref in refs:
                keys = {
                    str(ref.get("content_key") or ""),
                    self._content_id(ref.get("item") or {}, platform),
                    self._content_url(ref.get("item") or {}, platform),
                    content_identity(ref.get("item") or {}, platform),
                }
                for key in keys:
                    if key:
                        refs_by_key[key] = ref
        job_store.log(self.job_id, f"已有输出入库完成：{len(contents)} 条，待分析 {ingested_count} 条")
        return refs_by_key

    @staticmethod
    def _select_distinct_contents(
        contents: list[dict], platform: str, limit: int
    ) -> list[dict]:
        selected: list[dict] = []
        identities: set[str] = set()
        for content in contents:
            identity = content_identity(content, platform)
            if not identity or identity in identities:
                continue
            identities.add(identity)
            selected.append(content)
            if len(selected) >= limit:
                break
        return selected

    def _refs_by_content_key(self, refs: list[dict]) -> dict[str, dict]:
        refs_by_key: dict[str, dict] = {}
        for ref in refs:
            item = ref.get("item") or {}
            platform = str(ref.get("platform") or "")
            keys = {
                str(ref.get("content_key") or ""),
                self._content_id(item, platform),
                self._content_url(item, platform),
                content_identity(item, platform),
            }
            for key in keys:
                if key:
                    refs_by_key[key] = ref
        return refs_by_key

    def _subject_content_key(self, subject: AuditSubject, refs_by_key: dict[str, dict]) -> str:
        ref = refs_by_key.get(subject.note_id) or refs_by_key.get(subject.url)
        if ref:
            return str(ref.get("content_key") or subject.note_id)
        return subject.note_id or subject.url

    def _write_result_json(self, note_id: str, result: dict) -> Path:
        result_dir = settings.outputs_dir / self.job_id / "results"
        result_dir.mkdir(parents=True, exist_ok=True)
        safe_note_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in note_id) or "unknown"
        result_path = result_dir / f"{safe_note_id}.result.json"
        self._write_execution_json(result_path, result)
        return result_path

    def _write_execution_json(self, path: Path, payload: dict) -> None:
        from backend.investigation_creation.execution_health import publish_json
        health = getattr(self, "_execution_health", None)
        with self._geographic_commit_guard() if health is None else nullcontext():
            with audit_storage_write():
                path.parent.mkdir(parents=True, exist_ok=True)
                publish_json(path, payload, health=health)

    def _resolve_source_root(self, source_output_id: str | None) -> Path:
        if not source_output_id:
            raise ValueError("source_output_id is required when run_crawler is false")

        outputs_root = settings.outputs_dir.resolve()
        source_root = (outputs_root / source_output_id).resolve()
        source_root.relative_to(outputs_root)
        if not source_root.exists() or not source_root.is_dir():
            raise ValueError(f"output not found: {source_output_id}")
        return source_root

    def _empty_crawl_hint(self, crawl_dir: Path, platform: str) -> str:
        stderr_path = crawl_dir / "mediacrawler_stderr.log"
        base = "MediaCrawler 本次没有产出内容，分析阶段未触发。"
        if not stderr_path.exists():
            return base

        stderr_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-6000:]
        if platform == "dy" and "page: 1 is empty,[]" in stderr_tail:
            return (
                f"{base}抖音搜索第一页返回空列表，常见原因是登录态失效、请求过频或平台风控；"
                f"建议稍后重试，或重新打开可见浏览器完成登录/验证。日志：{stderr_path}"
            )
        if "账号也许被风控" in stderr_tail:
            return f"{base}MediaCrawler 日志提示账号可能被风控；建议稍后重试或重新登录。日志：{stderr_path}"
        if stderr_tail.strip():
            return f"{base}请检查 MediaCrawler 日志：{stderr_path}"
        return base

    def _configure_upload_source(self, verified, requested_mode):
        self._upload_manifest = None
        if requested_mode == "upload" or (verified or {}).get("crawl_mode") == "upload":
            if (not verified or verified.get("platform") != "local"
                    or verified.get("crawl_mode") != "upload" or verified.get("run_crawler") is not False):
                raise ValueError("upload execution requires a verified frozen Run")
            manifest = verified.get("upload_manifest")
            if not isinstance(manifest, dict) or not manifest.get("assets"):
                raise ValueError("upload execution requires a frozen asset manifest")
            self._upload_manifest = manifest

    def _validated_upload_refs(self):
        from backend.investigation_creation.upload_source import validate_selected_upload
        memberships, refs = self.ingestion.validated_selection_for_task(self.job_id)
        validate_selected_upload(self._upload_manifest, memberships, refs)
        by_id = {ref["content_key"]: ref for ref in refs}
        return [by_id[asset["id"]] for asset in self._upload_manifest["assets"]]

    def _ready_upload_asset(self, asset_id):
        from backend.uploaded_media.staging import stage_asset, UploadMediaNotReady
        asset = next((a for a in self._upload_manifest["assets"] if a["id"] == asset_id), None)
        if asset is None:
            raise UploadMediaNotReady("附件不属于冻结清单")
        path = stage_asset(settings.outputs_dir / self.job_id, asset,
            store=getattr(self, "_upload_asset_store", None), owner=getattr(self, "_upload_owner", ""),
            session_id=self._upload_manifest["session_id"], stop=self._capacity_stop_requested)
        return path, asset

    def _normalize_upload_output(self):
        contents = []
        for order, asset in enumerate(self._upload_manifest["assets"]):
            item = dict(note_id=asset["id"], title=asset["filename"],
                        upload_attachment=dict(asset), upload_order=order)
            contents.append(item)
        return CrawlOutput(platform="local", contents=contents, comments=[],
                           output_dir=settings.outputs_dir / self.job_id)

    def _resume_source_root(self, job: dict) -> Path:
        current_root = settings.outputs_dir / self.job_id
        if job.get("run_crawler"):
            return current_root

        source_output_id = str(job.get("source_output_id") or "").strip()
        if not source_output_id:
            return current_root

        try:
            return self._resolve_source_root(source_output_id)
        except Exception as exc:
            job_store.log(self.job_id, f"继续分析：已有输出媒体目录不可用，回退当前任务目录：{exc}")
            return current_root

    def _prepare_triage_delivery(self, output, *, root, save_root, collect_media, route, stop_checker):
        """Publish selected media and its exact source before releasing this route."""
        from .geographic_media import TriageMediaReadiness, GeographicMediaNotReady, _fsync_directory
        from .scoped_selection import digest
        root = Path(root).resolve()
        source_dir = Path(output.output_dir).absolute().relative_to(root)
        item = {k: v for k, v in output.contents[0].items() if k != "triage_media_binding"}
        from .ingestion import _validated_collection_source
        source = item.get("collection_route_provenance")
        item["collection_route_provenance"] = _validated_collection_source(source) if source is not None else None
        key = content_identity(item, output.platform)
        binding = dict(job_id=self.job_id, platform=output.platform, content_key=key,
                       content_digest=digest(item), source_dir=str(source_dir))
        if "triage_media_binding" in output.contents[0]:
            saved = TriageMediaReadiness.validate_item_binding(output.contents[0], self.job_id, output.platform, key)
            if saved != binding:
                raise GeographicMediaNotReady("triage recovery source changed after readiness")
        policy = self._geographic_media_policy(item, output.platform, collect_media)
        if (TriageMediaReadiness.required(**policy)
                and Path(output.output_dir).absolute() == Path(save_root).absolute()):
            raise GeographicMediaNotReady("required triage media must come from an exact detail attempt")

        def fence():
            self._assert_geographic_lease()
            if settings.app_auth_mode == "required":
                from backend.task_admission.execution import assert_execution
                self._assert_collection_execution()
            if stop_checker and stop_checker():
                raise _TriagePreparationStopped("triage media preparation stopped")

        def download(url, target, **budget):
            fence()
            job = job_store.get(self.job_id) or {}
            return download_url_with_error(url, target, platform=output.platform,
                referer=self._content_url(item, output.platform),
                collection_route_provenance=item.get("collection_route_provenance"),
                owner_id=str(job.get("owner_user_id") or "local-user"), execution_id=self.job_id,
                route_context=route, required_route=True,
                direct_egress_pin=getattr(self, "_direct_egress_pin", None), **budget)

        ffmpeg = self.audio._resolve_ffmpeg() if policy["video_urls"] and collect_media and policy["analysis_scope"] != "image_text" else ""
        TriageMediaReadiness(root).prepare(binding, **policy, route=route,
            download=download, ffmpeg=ffmpeg, fence=fence)
        config = (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config")
        if output.platform == "dy" and collect_media and config:
            from .comment_media_delivery import prepare
            prepare(root, binding, output.comments, config, owner_id=str((job_store.get(self.job_id) or {}).get("owner_user_id") or "local-user"),
                download=download, fence=fence, task_root=root.parent, health=getattr(self, "_execution_health", None), route_available=route is not None and not (getattr(settings, "crawler_proxy_trial_id", "") or os.environ.get("MEDIACRAWLER_PROXY_TRIAL_ID")))
        item["triage_media_binding"] = binding
        output.contents = [item]
        # The adapter already wrote a complete raw snapshot. Upgrade it only after
        # readiness so both queue delivery and crash recovery retain the binding.
        directory = Path(save_root) / PLATFORM_DATA_DIRS[output.platform] / "detail_completed"
        directory.mkdir(parents=True, exist_ok=True)
        receipt = directory / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        payload = dict(contents=output.contents, comments=output.comments,
                       creators=output.creators, attempt_root=str(Path(output.output_dir).absolute()))
        pending = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
                pending = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            fence()
            from backend.investigation_creation.execution_health import commit_guard
            health = getattr(self, "_execution_health", None)
            guard = commit_guard(health) if health is not None else self._geographic_commit_guard()
            with guard:
                os.replace(pending, receipt)
            _fsync_directory(directory)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def _triage_ready_media(self, item, platform, media_root, collect_media):
        from .geographic_media import TriageMediaReadiness
        binding = TriageMediaReadiness.validate_item_binding(
            item, Path(media_root).name, platform, content_identity(item, platform))
        policy = self._geographic_media_policy(item, platform, collect_media)
        root = Path(media_root) / "crawler"
        ready = TriageMediaReadiness(root).load(binding, **policy, fence=self._assert_geographic_lease)
        from .comment_media_delivery import load_binding
        if platform == "dy" and collect_media and (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config"):
            ready["comment_media"] = load_binding(root, binding, fence=self._assert_geographic_lease)
        return ready, dict(root=str(root), binding=binding, policy=policy)

    def _geographic_media_policy(self, item, platform, collect_media):
        return dict(collect_media=collect_media, image_urls=self._image_urls(item, platform),
            video_urls=self._video_urls(item, platform), image_limit=settings.max_images_per_note,
            analysis_scope=self._analysis_media_scope())

    def _prepare_geographic_delivery(self, content, *, binding, root, route, fence):
        from .geographic_media import GeographicMediaReadiness
        item = content["raw_source"]["post"]
        policy = self._geographic_media_policy(item, binding["platform"], self._geographic_collect_media)
        lease_fence = fence
        def check_ready_fence():
            lease_fence()
            self._assert_geographic_lease()
            current = (job_store.get(self.job_id) or {}).get("control") or {}
            if current.get("stop_all_requested") or current.get("crawl_stop_requested"):
                raise CollectionRouteError("SUPPLEMENT_DEFERRED")
        if getattr(self, '_geographic_recovery_enabled', False) and route is None:
            return GeographicMediaReadiness(root).load(binding, **policy, fence=check_ready_fence)
        job = job_store.get(self.job_id) or {}
        def download(url, target, **budget):
            check_ready_fence()
            return download_url_with_error(url, target, platform=binding["platform"],
                referer=self._content_url(item, binding["platform"]),
                collection_route_provenance=item.get("collection_route_provenance"),
                owner_id=str(job.get("owner_user_id") or "local-user"), execution_id=self.job_id,
                route_context=route, required_route=True, **budget)
        ready = GeographicMediaReadiness(root).prepare(binding, **policy, route=route,
            download=download, ffmpeg=self.audio._resolve_ffmpeg(), fence=check_ready_fence)
        config = (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config")
        if binding["platform"] == "dy" and self._geographic_collect_media and config:
            from .comment_media_delivery import prepare
            ready["comment_media"] = prepare(root, binding, content["raw_source"].get("comments", []), config,
                owner_id=str(job.get("owner_user_id") or "local-user"), download=download, fence=check_ready_fence, task_root=Path(root).parent.parent, health=getattr(self, "_execution_health", None),
                route_available=route is not None and not (getattr(settings, "crawler_proxy_trial_id", "") or os.environ.get("MEDIACRAWLER_PROXY_TRIAL_ID")))
        return ready

    def _geographic_ready_media(self, platform, note_id, media_root, collect_media):
        from .geographic_media import GeographicMediaNotReady, GeographicMediaReadiness
        self._assert_geographic_lease()
        _, refs = self.ingestion.validated_selection_for_task(self.job_id)
        ref = next((r for r in refs if r["platform"] == platform and r["content_key"] == note_id), None)
        if ref is None or not ref.get("geographic_binding"):
            raise GeographicMediaNotReady("approved geographic delivery is missing")
        ready = GeographicMediaReadiness(media_root / "crawler" / "geographic").load(
            ref["geographic_binding"], **self._geographic_media_policy(ref["item"], platform, collect_media),
            fence=self._assert_geographic_lease)
        from .comment_media_delivery import load_binding
        if platform == "dy" and collect_media and (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config"):
            ready["comment_media"] = load_binding(media_root / "crawler" / "geographic", ref["geographic_binding"], fence=self._assert_geographic_lease)
        return ready

    def _build_subjects(
        self,
        platform: str,
        contents: list[dict],
        comments: list[dict],
        media_root: Path,
        creators: list[dict] | None = None,
        *,
        include_media: bool = True,
    ) -> list[AuditSubject]:
        comments_by_note: dict[str, list[dict]] = {}
        for comment in comments:
            note_id = self._content_id(comment, platform)
            comments_by_note.setdefault(note_id, []).append(comment)
        creators_by_key = self._creator_lookup(creators or [])

        subjects = []
        for item in contents:
            note_id = self._content_id(item, platform)
            media_readiness = None
            ready = {}
            if getattr(self, "_triage_local_media", False) and "triage_media_binding" not in item:
                from .geographic_media import GeographicMediaNotReady
                raise GeographicMediaNotReady("selected triage content has no prepared media binding")
            if getattr(self, "_upload_manifest", None) and platform == "local":
                # Readiness is checked inside the per-subject failure boundary.
                local_video_paths, local_image_paths, image_urls, video_urls = [], [], [], []
            elif "triage_media_binding" in item:
                ready, media_readiness = self._triage_ready_media(item, platform, media_root, include_media)
                local_video_paths, local_image_paths = ready["videos"], ready["images"]
                image_urls, video_urls = [], []
            elif getattr(self, "_geographic_entry", False):
                ready = self._geographic_ready_media(platform, note_id, media_root, include_media)
                local_video_paths, local_image_paths = ready["videos"], ready["images"]
                image_urls, video_urls = [], []
            elif include_media:
                local_video_paths = self._valid_local_video_paths(
                    note_id,
                    self._find_local_media(
                        media_root,
                        platform,
                        note_id,
                        "videos",
                        VIDEO_EXTENSIONS,
                    ),
                )
                local_image_paths = self._find_local_media(
                    media_root,
                    platform,
                    note_id,
                    "images",
                    IMAGE_EXTENSIONS,
                )
                image_urls = (
                    [] if local_video_paths else self._image_urls(item, platform)
                )
                video_urls = (
                    [] if local_video_paths else self._video_urls(item, platform)
                )
            else:
                local_video_paths = []
                local_image_paths = []
                image_urls = []
                video_urls = []
            if (include_media and platform == "dy" and not ready.get("comment_media")
                    and (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config")
                    and "triage_media_binding" not in item and not getattr(self, "_geographic_entry", False)):
                from .comment_media_delivery import load_binding, ordinary_binding
                ready["comment_media"] = load_binding(Path(media_root) / "crawler",
                    ordinary_binding(self.job_id, platform, item), fence=self._assert_geographic_lease)
            if (include_media and platform == "dy"
                    and (getattr(self, "prompt_profile_snapshot", {}) or {}).get("comment_media_config")):
                from .comment_media_delivery import complete_manifest_scope
                ready["comment_media"] = complete_manifest_scope(
                    ready.get("comment_media"), comments_by_note.get(note_id, []), note_id)
            subjects.append(
                AuditSubject(
                    platform=platform,
                    note_id=note_id,
                    url=self._content_url(item, platform),
                    title=str(item.get("title", "") or ""),
                    desc=str(item.get("desc", "") or ""),
                    author=self._author_info(item, platform, creators_by_key),
                    image_urls=image_urls,
                    video_urls=video_urls,
                    comments=comments_by_note.get(note_id, []),
                    local_image_paths=local_image_paths,
                    local_video_paths=local_video_paths,
                    collection_route_provenance=item.get("collection_route_provenance"),
                    media_readiness=media_readiness,
                    comment_media_manifest=ready.get("comment_media"),
                )
            )
        return subjects

    def _content_id(self, item: dict, platform: str) -> str:
        id_fields = {
            "xhs": ("note_id",),
            "dy": ("aweme_id", "note_id"),
            "ks": ("video_id", "note_id"),
        }
        for field in id_fields.get(platform, ("note_id",)):
            value = item.get(field)
            if value:
                return str(value)
        return ""

    def _creator_lookup(self, creators: list[dict]) -> dict[str, dict]:
        lookup: dict[str, dict] = {}
        for creator in creators:
            for key in self._author_keys(creator):
                lookup.setdefault(key, creator)
        return lookup

    def _author_keys(self, item: dict) -> set[str]:
        keys = set()
        for field in ("user_id", "author_id", "sec_uid", "short_user_id", "user_unique_id"):
            value = item.get(field)
            if value:
                keys.add(str(value))
        return keys

    def _author_info(self, item: dict, platform: str, creators_by_key: dict[str, dict] | None = None) -> dict:
        if platform == "local" and getattr(self, "_upload_manifest", None):
            return {}
        creator = {}
        for key in self._author_keys(item):
            creator = (creators_by_key or {}).get(key) or {}
            if creator:
                break

        author = {
            "platform": platform,
            "user_id": str(item.get("user_id") or item.get("author_id") or ""),
            "sec_uid": str(item.get("sec_uid") or ""),
            "short_user_id": str(item.get("short_user_id") or ""),
            "user_unique_id": str(item.get("user_unique_id") or ""),
            "nickname": str(item.get("nickname") or item.get("user_nickname") or creator.get("nickname") or ""),
            "avatar": str(item.get("avatar") or creator.get("avatar") or ""),
            "signature": str(item.get("user_signature") or creator.get("desc") or ""),
            "ip_location": str(item.get("ip_location") or creator.get("ip_location") or ""),
        }
        if platform == "dy":
            from .creator_url import account_identity_text, douyin_numeric_user_id, douyin_sec_uid
            author.update(
                user_id=douyin_numeric_user_id(item.get("user_id")) or douyin_numeric_user_id(item.get("author_id")),
                sec_uid=douyin_sec_uid(item.get("sec_uid")),
                short_user_id=account_identity_text(item.get("short_user_id")),
                user_unique_id=account_identity_text(item.get("user_unique_id")),
                profile_url=job_store.author_profile_url(platform, item),
            )
        return author

    def _content_url(self, item: dict, platform: str) -> str:
        url_fields = {
            "xhs": ("note_url",),
            "dy": ("aweme_url",),
            "ks": ("video_url",),
        }
        for field in url_fields.get(platform, ("note_url",)):
            value = item.get(field)
            if value:
                return str(value)
        return ""

    def _image_urls(self, item: dict, platform: str) -> list[str]:
        if platform == "dy":
            return split_csv_urls(item.get("note_download_url") or item.get("cover_url"))
        if platform == "ks":
            return split_csv_urls(item.get("video_cover_url"))
        return split_csv_urls(item.get("image_list"))

    def _video_urls(self, item: dict, platform: str) -> list[str]:
        if platform == "dy":
            if self._is_douyin_image_note(item):
                return []
            return self._filter_video_urls(split_csv_urls(item.get("video_download_url")))
        if platform == "ks":
            return self._filter_video_urls(split_csv_urls(item.get("video_play_url")))
        return self._filter_video_urls(split_csv_urls(item.get("video_url")))

    def _is_douyin_image_note(self, item: dict) -> bool:
        aweme_type = str(item.get("aweme_type") or "").strip()
        return aweme_type == "68" and bool(str(item.get("note_download_url") or "").strip())

    def _filter_video_urls(self, urls: list[str]) -> list[str]:
        return [url for url in urls if not self._looks_like_audio_url(url)]

    def _looks_like_audio_url(self, url: str) -> bool:
        clean = str(url or "").split("?", 1)[0].split("#", 1)[0].lower()
        return any(clean.endswith(ext) for ext in AUDIO_URL_EXTENSIONS)

    def _find_local_media(self, media_root: Path, platform: str, note_id: str, media_type: str, extensions: set[str]) -> list[str]:
        platform_dir = PLATFORM_DATA_DIRS.get(platform, platform)
        candidates = [
            media_root / "crawler" / platform_dir / media_type / note_id,
            media_root / "assets" / note_id / media_type,
        ]
        geographic_root = media_root / "crawler" / "geographic"
        ingestion = getattr(self, "ingestion", None)
        if geographic_root.is_dir() and ingestion is not None:
            # Only a validated, approved delivery may identify its exact detail
            # attempt. Never search candidate, failed-attempt or sibling folders.
            _, refs = ingestion.validated_selection_for_task(self.job_id)
            for ref in refs:
                if ref["platform"] != platform or ref["content_key"] != note_id:
                    continue
                binding = ref.get("geographic_binding")
                if not binding:
                    continue
                attempt_id = binding.get("attempt_id")
                if (binding.get("job_id") != self.job_id or binding.get("platform") != platform
                        or binding.get("content_key") != note_id
                        or not isinstance(attempt_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", attempt_id)
                        or not re.fullmatch(r"[A-Za-z0-9_-]+", note_id)):
                    raise ValueError("invalid geographic media delivery binding")
                folder = geographic_root / "details" / attempt_id / platform_dir / media_type / note_id
                Path(ref["raw_item_path"]).resolve().relative_to((geographic_root / "delivered").resolve())
                folder.resolve().relative_to(media_root.resolve())
                for path in folder.iterdir() if folder.is_dir() else ():
                    path.resolve().relative_to(media_root.resolve())
                candidates.append(folder)
        files: list[Path] = []
        for folder in candidates:
            if folder.exists():
                files.extend(
                    path
                    for path in folder.iterdir()
                    if path.is_file() and path.suffix.lower() in extensions
                )
        return [str(path) for path in sorted(files)]

    def _valid_local_video_paths(self, note_id: str, paths: list[str]) -> list[str]:
        valid = []
        for raw_path in paths:
            path = Path(raw_path)
            if self._is_probably_video_file(path):
                valid.append(str(path))
                continue
            job_store.log(self.job_id, f"笔记 {note_id}：跳过非视频媒体文件 {path.name}")
        return valid

    def _is_probably_video_file(self, path: Path) -> bool:
        try:
            with path.open("rb") as handle:
                header = handle.read(64)
        except OSError:
            return False
        if not header or header.startswith(AUDIO_FILE_SIGNATURES):
            return False
        if b"ftyp" in header[:16]:
            return True
        if header.startswith(b"\x1a\x45\xdf\xa3"):
            return True
        if header.startswith(b"RIFF") and b"AVI " in header[:16]:
            return True
        return False

    def _analyze_subject(self, subject: AuditSubject) -> dict:
        self._assert_execution_health()
        if getattr(self, "_geographic_entry", False):
            ready = self._geographic_ready_media(subject.platform, subject.note_id,
                settings.outputs_dir / self.job_id, self._geographic_collect_media)
            subject.local_image_paths, subject.local_video_paths = ready["images"], ready["videos"]
            subject.image_urls, subject.video_urls = [], []
        from backend.task_admission.resources import analysis_capacity
        with analysis_capacity(self._capacity_stop_requested) if settings.app_auth_mode == "required" else nullcontext():
            if getattr(self, "_upload_manifest", None):
                self._current_audit_stage = "upload_media_readiness"
                path, asset = self._ready_upload_asset(subject.note_id)
                subject.local_image_paths = [str(path)] if asset["media_type"] == "image" else []
                subject.local_video_paths = [str(path)] if asset["media_type"] == "video" else []
                subject.image_urls, subject.video_urls = [], []
            if subject.media_readiness is not None:
                from .geographic_media import TriageMediaReadiness
                handoff = subject.media_readiness
                ready = TriageMediaReadiness(handoff["root"]).load(handoff["binding"],
                    **handoff["policy"], fence=self._assert_geographic_lease)
                subject.local_image_paths, subject.local_video_paths = ready["images"], ready["videos"]
                subject.image_urls, subject.video_urls = [], []
            return self._analyze_subject_with_capacity(subject)

    def _capacity_stop_requested(self):
        self._assert_execution_health()
        execution = getattr(self, "_admission_execution", None)
        if execution:
            from backend.task_admission.execution import assert_execution
            self._assert_collection_execution(execution)
        control = job_store.control(self.job_id)
        return bool(control.get("stop_all_requested") or control.get("analysis_stop_requested") or control.get("analysis_paused"))

    def _analyze_subject_with_capacity(self, subject: AuditSubject) -> dict:
        authoritative_m3 = bool(getattr(self, "authoritative_m3", False))
        self._audit_gaps = []
        self._audit_note_id = subject.note_id
        note_dir = settings.outputs_dir / self.job_id / "assets" / subject.note_id
        started_at = perf_counter()
        job_store.log(
            self.job_id,
            f"笔记 {subject.note_id}：准备分析，本地图片 {len(subject.local_image_paths)}，"
            f"本地视频 {len(subject.local_video_paths)}，远程图片 {len(subject.image_urls)}，远程视频 {len(subject.video_urls)}",
        )

        self._current_audit_stage = "post_translation"
        self._translate_subject_texts(subject)
        self._validate_authoritative_subject_configuration(subject)

        job_store.log(self.job_id, f"笔记 {subject.note_id}：开始图片分析")
        self._current_audit_stage = "image_audit"
        image_analyses = self._analyze_images(subject, note_dir / "images")
        if authoritative_m3 and (
            subject.local_image_paths or subject.image_urls
        ) and not image_analyses:
            raise AuditProviderCallError(
                "visual audit produced no image result for selected content"
            )
        job_store.log(self.job_id, f"笔记 {subject.note_id}：图片分析完成，共 {len(image_analyses)} 张")

        job_store.log(self.job_id, f"笔记 {subject.note_id}：开始视频分析")
        self._current_audit_stage = "video_audit"
        video_results = self._analyze_videos(subject, note_dir / "videos")
        if authoritative_m3 and (
            subject.local_video_paths or subject.video_urls
        ) and not video_results:
            raise AuditProviderCallError(
                "visual audit produced no video result for selected content"
            )
        job_store.log(self.job_id, f"笔记 {subject.note_id}：视频分析完成，共 {len(video_results)} 个")

        media_summary = self._media_summary_for_comment_audit(image_analyses, video_results)
        self._current_audit_stage = "comment_audit"
        audited_comments = self._audit_comments(subject, media_summary)
        evidence_index = self._build_evidence_index(subject, image_analyses, video_results, audited_comments)
        evidence_index_path = self._write_evidence_index(subject.note_id, evidence_index)
        prompt = self._render_compact_fusion_prompt(subject, evidence_index, audited_comments)
        self._current_audit_stage = "fusion_audit"
        try:
            audit = self._run_fusion_audit(
                subject.note_id,
                prompt,
                contract_validator=(
                    lambda value: self._validate_v2_fusion_contract(
                        self._decode_fusion_wire_codes(
                            self._recover_truncated_fusion_audit(value),
                            self._fusion_wire_codebook(),
                        ),
                        evidence_index,
                        visible_evidence_ids=self._fusion_visible_ids(prompt),
                    )
                ) if self._is_ruleset_v2() else None,
            )
        except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
            raise
        except Exception as exc:
            self._record_audit_gap(exc, stage="fusion_audit", label="整帖汇总审核", source="post")
            audit = self._partial_fusion_result(subject, evidence_index)
        audit = self._recover_truncated_fusion_audit(audit)
        audit["content_title"] = self._ensure_content_title(audit, subject, evidence_index)
        elapsed = perf_counter() - started_at
        job_store.log(self.job_id, f"笔记 {subject.note_id}：全部分析完成，总耗时 {elapsed:.1f}s")

        job_root = settings.outputs_dir / self.job_id
        evidence_items = self._normalize_evidence_items(
            audit,
            subject,
            evidence_index,
            comments=audited_comments,
        )
        existing_evidence_ids = {str(item.get("evidence_id") or "") for item in evidence_items}
        if not self._is_ruleset_v2():
            evidence_items.extend(
                item
                for item in self._comment_evidence_items(audited_comments)
                if str(item.get("evidence_id") or "") not in existing_evidence_ids
            )
        evidence_index["final_evidence_refs"] = [
            str(item.get("evidence_id") or "")
            for item in evidence_items
            if item.get("evidence_id")
        ]
        self._write_evidence_index(subject.note_id, evidence_index)
        rule_matches = self._normalize_rule_matches(audit)
        if not rule_matches and evidence_items:
            rule_matches = self._infer_rule_matches_from_evidence_items(evidence_items)
        all_evidence_ids = {
            str(item.get("evidence_id") or "")
            for item in evidence_items
            if item.get("evidence_id")
        }
        main_evidence_ids = {
            str(item.get("evidence_id") or "")
            for item in evidence_items
            if item.get("primary_modality") != "comment"
        }
        rule_matches = self._rule_matches_for_evidence_ids(rule_matches, all_evidence_ids)
        scoring = (
            {
                "score_breakdown": [],
                "category_scores": [],
                "risk_score": 0,
                "risk_level": "none",
                "decision": "pass",
            }
            if self._is_ruleset_v2()
            else self._score_rule_matches(rule_matches)
        )
        evidence_risk = self._risk_from_evidence_items(evidence_items)
        main_evidence_risk = self._risk_from_evidence_items([
            item for item in evidence_items if item.get("primary_modality") != "comment"
        ])
        comment_evidence_risk = self._risk_from_evidence_items([
            item for item in evidence_items if item.get("primary_modality") == "comment"
        ])
        suggested_decision = str(audit.get("decision_suggestion") or audit.get("decision") or "review")
        suggested_risk_level = str(audit.get("risk_level_suggestion") or audit.get("risk_level") or "unknown")
        primary_risk = str(audit.get("primary_risk") or "")
        suggested_categories = audit.get("categories") if isinstance(audit.get("categories"), list) else []
        category_labels = suggested_categories or self._category_labels_from_evidence_items(evidence_items) or ([primary_risk] if primary_risk else [])
        if self._is_ruleset_v2():
            risk_level = evidence_risk["risk_level"]
            risk_score = self._risk_score_for_level(risk_level)
            comment_dominant = (
                risk_level != "none"
                and self._risk_level_rank(comment_evidence_risk["risk_level"])
                > self._risk_level_rank(main_evidence_risk["risk_level"])
            )
            decision = (
                "review"
                if comment_dominant
                else self._decision_for_level(risk_level)
            )
            risk_basis = (
                "comment_evidence"
                if comment_dominant and not main_evidence_ids
                else "comment_evidence_dominant"
                if comment_dominant
                else "max_evidence_risk"
                if risk_level != "none"
                else "validated_no_risk"
            )
            category_scores = self._normalize_category_scores(
                [],
                category_labels,
                risk_score,
                risk_level,
            )
            score_breakdown = []
            if risk_level == "none":
                primary_risk = ""
                suggested_categories = []
                category_labels = []
                category_scores = []
        elif evidence_risk["risk_level"] != "none":
            risk_score = evidence_risk["risk_score"]
            risk_level = evidence_risk["risk_level"]
            comment_dominant = (
                self._risk_level_rank(comment_evidence_risk["risk_level"])
                > self._risk_level_rank(main_evidence_risk["risk_level"])
            )
            decision = "review" if comment_dominant else evidence_risk["decision"]
            risk_basis = "comment_evidence" if comment_dominant and not main_evidence_ids else (
                "comment_evidence_dominant" if comment_dominant else "max_evidence_risk"
            )
            category_scores = self._normalize_category_scores(
                [],
                category_labels,
                risk_score,
                risk_level,
            )
            score_breakdown = scoring["score_breakdown"]
        elif scoring["score_breakdown"]:
            risk_score = scoring["risk_score"]
            risk_level = scoring["risk_level"]
            decision = scoring["decision"]
            risk_basis = "rule_score"
            category_scores = scoring["category_scores"]
            score_breakdown = scoring["score_breakdown"]
        elif evidence_items and not main_evidence_ids:
            decision = "review"
            risk_level = comment_evidence_risk["risk_level"]
            risk_basis = "comment_evidence"
            risk_score = comment_evidence_risk["risk_score"]
            category_scores = self._normalize_category_scores(
                [],
                category_labels,
                risk_score,
                risk_level,
            )
            score_breakdown = []
        else:
            decision = suggested_decision
            risk_level = suggested_risk_level
            risk_basis = "model_suggestion"
            risk_score = self._normalize_risk_score(audit.get("risk_score"), risk_level)
            category_scores = self._normalize_category_scores(
                audit.get("category_scores"),
                suggested_categories,
                risk_score,
                risk_level,
            )
            score_breakdown = audit.get("score_breakdown") if isinstance(audit.get("score_breakdown"), list) else []
        risk_evidence = self._normalize_fusion_evidence(audit, evidence_items=evidence_items)
        if not primary_risk and category_scores:
            primary_risk = str(category_scores[0].get("category") or "")
        categories = suggested_categories
        if not categories and category_scores:
            categories = [str(item.get("category") or "") for item in category_scores if item.get("category")]
        risk_frames = self._collect_risk_frames(
            video_results,
            job_root,
            decision,
            risk_level,
            risk_evidence=risk_evidence,
            audit_summary=audit.get("summary", ""),
        )
        risk_images = (
            []
            if self._is_ruleset_v2() and risk_level == "none"
            else self._collect_risk_images(image_analyses, job_root)
        )
        audit_gaps = list(self._audit_gaps)
        fusion_incomplete = any(gap["stage"] == "fusion_audit" for gap in audit_gaps)
        if audit_gaps:
            if fusion_incomplete or decision == "pass":
                decision = "review"
            if risk_level in {"none", "pass", "unknown", ""}:
                risk_level, risk_score, risk_basis = "unknown", None, "incomplete_audit"
            elif fusion_incomplete:
                risk_basis = "stage_evidence_pending_fusion"
        has_risk = bool(risk_evidence) or bool(risk_frames) or bool(risk_images) or (
            not audit_gaps and decision in ("review", "reject")
        )

        comment_stats = self._comment_audit_stats(audited_comments)
        summary = audit.get("summary", "")
        if audit_gaps:
            summary = (f"部分完成：{len(audit_gaps)} 个审核环节未完成、需人工复核；"
                       "结论仅覆盖已审核内容。" + summary)
        if comment_stats["failed"]:
            summary = (f"部分完成：评论 {comment_stats['completed']}/{comment_stats['total']} 条已审核，"
                       f"{comment_stats['failed']} 条未完成、需人工复核；结论仅覆盖已审核内容。" + summary)
        result = {
            "note_id": subject.note_id,
            "url": subject.url,
            "title": subject.title,
            "title_zh": subject.title_zh,
            "desc": subject.desc,
            "desc_zh": subject.desc_zh,
            "author": subject.author,
            "prompt_category": self.prompt_set.category,
            "prompt_version": self.prompt_set.prompt_version,
            "content_title": audit.get("content_title", ""),
            "summary": summary,
            "decision": decision,
            "risk_level": risk_level,
            "risk_score": risk_score,
            "primary_risk": primary_risk,
            "categories": categories,
            "category_scores": category_scores,
            "score_breakdown": score_breakdown,
            "risk_basis": risk_basis,
            "evidence_items": evidence_items,
            "rule_matches": rule_matches,
            "evidence": [] if self._is_ruleset_v2() else audit.get("evidence", []),
            "risk_evidence": risk_evidence,
            "risk_frames": risk_frames,
            "risk_images": risk_images,
            "has_risk": has_risk,
            "evidence_index": evidence_index,
            "evidence_index_path": str(evidence_index_path),
            "evidence_index_rel": self._to_job_rel(str(evidence_index_path), job_root),
            "image_analyses": image_analyses,
            "video_results": video_results,
            "comments": audited_comments,
            "comments_count": len(audited_comments),
            "comment_audit_stats": comment_stats,
            "audit_completion_status": "partial" if comment_stats["failed"] or audit_gaps else "completed",
            "audit_gaps": audit_gaps,
            "manual_review_required": bool(audit_gaps or comment_stats["failed"]),
            "raw_audit": audit,
        }
        if getattr(self, "authoritative_m3", False):
            provenance = dict(audit.get("_provider_provenance") or {})
            completed_modalities = [] if fusion_incomplete else ["text"]
            provenance["audit_completion_status"] = result["audit_completion_status"]
            provenance["incomplete_stages"] = sorted({gap["stage"] for gap in audit_gaps})
            vision_models: list[str] = []
            if any(item.get("audit_status") != "unreviewed" for item in image_analyses):
                completed_modalities.append("vision")
                vision_models.append(str(settings.qwen_image_audit_model or ""))
            if video_results:
                if "vision" not in completed_modalities and not any(
                    gap["stage"] in {"video_segment_audit", "ocr_extraction"} for gap in audit_gaps
                ):
                    completed_modalities.append("vision")
                vision_models.extend(
                    str(item.get("review_model") or settings.qwen_contact_sheet_model or "")
                    for item in video_results
                )
                if any(
                    str((item.get("transcript") or {}).get("completion_status") or "")
                    in {"completed", "no_speech"}
                    for item in video_results
                ):
                    completed_modalities.append("asr")
                elif any(
                    str((item.get("transcript") or {}).get("completion_status") or "")
                    == "no_audio_track"
                    for item in video_results
                ):
                    completed_modalities.append("no_audio_track")
            provenance["completed_modalities"] = completed_modalities
            provenance["vision_models"] = sorted(
                {model for model in vision_models if model}
            )
            result["model_provenance"] = provenance
        return result

    def _validate_authoritative_subject_configuration(
        self, subject: AuditSubject
    ) -> None:
        if not getattr(self, "authoritative_m3", False):
            return
        required_models: dict[str, str] = {}
        if subject.local_image_paths or subject.image_urls:
            required_models["QWEN_IMAGE_AUDIT_MODEL"] = (
                settings.qwen_image_audit_model
            )
        if subject.local_video_paths or subject.video_urls:
            required_models["QWEN_CONTACT_SHEET_MODEL"] = (
                UPLOAD_VIDEO_REVIEW_MODEL if subject.platform == "local"
                else settings.qwen_contact_sheet_model
            )
        if not required_models:
            return
        try:
            QwenClient.validate_authoritative_vision_configuration(
                required_models=required_models
            )
        except Exception as exc:
            raise AuditProviderUnavailableError(str(exc)) from exc

    @staticmethod
    def _validate_authoritative_asr_configuration() -> None:
        errors: list[str] = []
        if settings.asr_engine == "xfyun":
            if not str(settings.xfyun_app_id or "").strip():
                errors.append("XFYUN_APP_ID")
            if not str(settings.xfyun_api_key or "").strip():
                errors.append("XFYUN_API_KEY")
            if not str(settings.xfyun_api_secret or "").strip():
                errors.append("XFYUN_API_SECRET")
        elif settings.use_remote_asr:
            if not settings.remote_asr_base_url:
                errors.append("REMOTE_ASR_BASE_URL")
        elif settings.asr_engine == "dolphin":
            if not str(settings.dolphin_model or "").strip():
                errors.append("DOLPHIN_MODEL")
        elif settings.asr_engine == "whisper":
            if not str(settings.whisper_model or "").strip():
                errors.append("WHISPER_MODEL")
        else:
            errors.append("ASR_ENGINE")
        if errors:
            raise AuditProviderUnavailableError(
                "authoritative ASR Provider configuration is incomplete: "
                + ", ".join(sorted(set(errors)))
            )

    @staticmethod
    def _validated_authoritative_transcript(value: object) -> dict:
        if not isinstance(value, dict):
            raise AuditProviderCallError("ASR Provider response is not an object")
        if str(value.get("error") or "").strip():
            raise AuditProviderCallError(
                f"ASR Provider returned an error: {value.get('error')}"
            )
        text = value.get("text")
        segments = value.get("segments")
        if not isinstance(text, str) or not isinstance(segments, list):
            raise AuditProviderCallError("ASR Provider response has invalid text/segments")
        if any(not isinstance(segment, dict) for segment in segments):
            raise AuditProviderCallError("ASR Provider response has invalid segments")
        provider = str(value.get("asr_engine") or value.get("provider") or "").strip()
        if not provider:
            raise AuditProviderCallError("ASR Provider response has no provider identity")
        transcript = dict(value)
        transcript["completion_status"] = (
            "completed" if text.strip() or segments else "no_speech"
        )
        return transcript

    @staticmethod
    def _validated_authoritative_visual_response(
        value: object,
        *,
        response_contract: str,
        backend_library_identity: dict | None = None,
    ) -> dict:
        if not isinstance(value, dict) or not value:
            raise AuditProviderCallError(
                "visual Provider response is empty or not an object"
            )
        if str(value.get("error") or "").strip():
            raise AuditProviderCallError(
                f"visual Provider returned an error: {value.get('error')}"
            )

        def require_string(container: dict, field: str) -> None:
            if field not in container or not isinstance(container[field], str):
                raise AuditProviderCallError(
                    f"visual Provider response has invalid {field}"
                )

        def require_string_list(container: dict, field: str) -> None:
            values = container.get(field)
            if not isinstance(values, list) or any(
                not isinstance(item, str) for item in values
            ):
                raise AuditProviderCallError(
                    f"visual Provider response has invalid {field}"
                )

        def validate_optional_common_fields(
            container: dict, *, allow_none_risk_level: bool = False
        ) -> None:
            for field in ("rule_id", "id"):
                if field in container and not isinstance(container[field], str):
                    raise AuditProviderCallError(
                        f"visual Provider response has invalid {field}"
                    )
            if "matched_exemption_ids" in container:
                require_string_list(container, "matched_exemption_ids")
            if "risk_level" in container:
                allowed_risk_levels = {"low", "medium", "high"}
                if allow_none_risk_level:
                    allowed_risk_levels.add("none")
                if (not isinstance(container["risk_level"], str)
                        or container["risk_level"] not in allowed_risk_levels):
                    raise AuditProviderCallError(
                        "visual Provider response has invalid risk_level"
                    )

        def require_score(container: dict, field: str) -> None:
            score = container.get(field)
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not 0 <= score <= 100
            ):
                raise AuditProviderCallError(
                    f"visual Provider response has invalid {field}"
                )

        if response_contract == "image":
            require_string(value, "visual_summary")
            for optional_string in ("ocr_text", "benign_context", "safe_context"):
                if optional_string in value and not isinstance(
                    value[optional_string], str
                ):
                    raise AuditProviderCallError(
                        f"visual Provider response has invalid {optional_string}"
                    )
            risk_items = value.get("risk_items")
            if not isinstance(risk_items, list):
                raise AuditProviderCallError(
                    "visual Provider response has invalid risk_items"
                )
            for item in risk_items:
                if not isinstance(item, dict):
                    raise AuditProviderCallError(
                        "visual Provider response has a non-object risk item"
                    )
                for field in ("risk_type", "evidence", "reason", "severity"):
                    require_string(item, field)
                if item["severity"] not in {"low", "medium", "high"}:
                    raise AuditProviderCallError(
                        "visual Provider response has invalid severity"
                    )
                validate_optional_common_fields(item)
            return dict(value)

        if response_contract == "video_segment":
            require_string(value, "segment_summary")
            require_score(value, "segment_score")
            normalized = dict(value)
            if backend_library_identity is None:
                for field in ("risk_library_id", "risk_library_label"):
                    require_string(value, field)
            else:
                library_id = str(backend_library_identity.get("id") or "").strip()
                library_label = str(
                    backend_library_identity.get("title") or library_id
                ).strip()
                if not library_id or not library_label:
                    raise AuditProviderCallError(
                        "video review job has no backend risk library identity"
                    )
                normalized["risk_library_id"] = library_id
                normalized["risk_library_label"] = library_label
            if "segment_level" in value and (
                not isinstance(value["segment_level"], str)
                or value["segment_level"] not in {"none", "low", "medium", "high"}
            ):
                raise AuditProviderCallError(
                    "visual Provider response has invalid segment_level"
                )
            for risk_field in ("visual_risks", "ocr_risks", "asr_risks"):
                risk_items = value.get(risk_field)
                if not isinstance(risk_items, list):
                    raise AuditProviderCallError(
                        f"visual Provider response has invalid {risk_field}"
                    )
                for item in risk_items:
                    if not isinstance(item, dict):
                        raise AuditProviderCallError(
                            f"visual Provider response has a non-object {risk_field} item"
                        )
                    for field in ("risk_type", "reason"):
                        require_string(item, field)
                    require_score(item, "score")
                    if risk_field in {"visual_risks", "ocr_risks"}:
                        require_string_list(item, "frame_ids")
                    if risk_field == "ocr_risks":
                        require_string(item, "ocr_chunk_id")
                    elif risk_field == "asr_risks":
                        require_string(item, "asr_chunk_id")
                    validate_optional_common_fields(
                        item, allow_none_risk_level=True
                    )
            return normalized

        raise AuditProviderCallError(
            f"unknown authoritative visual response contract: {response_contract}"
        )

    def _translate_subject_texts(self, subject: AuditSubject) -> None:
        translator = getattr(self, "translator", None)
        qwen = getattr(self, "qwen", None)
        if translator is None or qwen is None:
            return
        source_fields: dict[str, str] = {}
        for source_field, target_field, label in (
            ("title", "title_zh", "标题"),
            ("desc", "desc_zh", "正文"),
        ):
            source_text = str(getattr(subject, source_field, "") or "").strip()
            if not source_text:
                setattr(subject, target_field, "")
                continue
            try:
                should_translate = translator.should_translate(
                    source_text,
                    trust_language_label=False,
                )
            except TypeError:
                should_translate = translator.should_translate(source_text)
            if not should_translate:
                setattr(subject, target_field, "")
                continue
            source_fields[source_field] = source_text

        if not source_fields:
            return
        prompt = (
            "你是社交平台文本翻译器。将输入中的外文标题和正文分别翻译成通顺、忠实的简体中文。"
            "不要审核、总结、改写或解释；原文相同的字段译文也必须分别填写。"
            "只输出合法JSON，字段固定为 title_zh 和 desc_zh；没有对应输入时输出空字符串。\n"
            "输入JSON：\n"
            + json.dumps(source_fields, ensure_ascii=False, separators=(",", ":"))
        )
        try:
            translated = qwen.audit_text(prompt, max_tokens=512, enable_thinking=False)
        except Exception as exc:
            if is_content_blocked(exc):
                self._record_audit_gap(exc, stage="post_translation", label="标题/正文翻译", source="text",
                                       note_id=subject.note_id)
                return
            job_store.log(self.job_id, f"笔记 {subject.note_id}：标题/正文翻译失败：{exc}")
            return

        translated_by_source: dict[str, str] = {}
        for source_field, target_field, label in (
            ("title", "title_zh", "标题"),
            ("desc", "desc_zh", "正文"),
        ):
            source_text = source_fields.get(source_field, "")
            if not source_text:
                continue
            translated_text = str(translated.get(target_field) or "").strip()
            if not translated_text and source_text in translated_by_source:
                translated_text = translated_by_source[source_text]
            if translated_text:
                translated_by_source[source_text] = translated_text
            setattr(subject, target_field, translated_text)
            if translated_text:
                job_store.log(self.job_id, f"笔记 {subject.note_id}：{label}翻译完成，译文长度={len(translated_text)}")
            else:
                job_store.log(self.job_id, f"笔记 {subject.note_id}：{label}翻译漏项")

    def _ensure_content_title(self, audit: dict, subject: AuditSubject, evidence_index: dict) -> str:
        current = self._normalize_content_title(audit.get("content_title"), subject.note_id)
        if current:
            return current

        job_store.log(self.job_id, f"笔记 {subject.note_id}：融合结果缺少短标题，补充生成一次")
        media_summaries = [
            str(item.get("visual_summary") or item.get("benign_context") or "").strip()
            for item in evidence_index.get("image_units") or []
            if item.get("visual_summary") or item.get("benign_context")
        ]
        media_summaries.extend(
            str(item.get("segment_summary") or "").strip()
            for item in evidence_index.get("segment_reviews") or []
            if item.get("segment_summary")
        )
        payload = {
            "title": self._truncate_text(subject.title, 240),
            "title_zh": self._truncate_text(subject.title_zh, 240),
            "desc": self._truncate_text(subject.desc, 500),
            "desc_zh": self._truncate_text(subject.desc_zh, 500),
            "summary": self._truncate_text(audit.get("summary", ""), 240),
            "media_summaries": [self._truncate_text(value, 120) for value in media_summaries[:6]],
        }
        prompt = (
            "请根据输入内容生成一个8至18字的中文短标题，概括内容主题。"
            "标题不能为空，不写审核结论、风险等级、平台名或内容ID。"
            "只输出合法JSON：{\"content_title\":\"短标题\"}\n"
            "输入JSON：\n"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )
        try:
            generated = self.qwen.audit_text(prompt, max_tokens=64, enable_thinking=False)
            title = self._normalize_content_title(
                generated.get("content_title") or generated.get("title"),
                subject.note_id,
            )
            if title:
                job_store.log(self.job_id, f"笔记 {subject.note_id}：短标题补充生成完成：{title}")
                return title
            job_store.log(self.job_id, f"笔记 {subject.note_id}：短标题补充生成漏项，使用本地兜底")
        except Exception as exc:
            job_store.log(self.job_id, f"笔记 {subject.note_id}：短标题补充生成失败，使用本地兜底：{exc}")
        return self._fallback_content_title(audit, subject)

    @staticmethod
    def _normalize_content_title(value, note_id: str = "") -> str:
        text = " ".join(str(value or "").strip().strip('"“”').split())
        if not text or text == str(note_id or "").strip() or text.isdigit():
            return ""
        return text[:18]

    def _fallback_content_title(self, audit: dict, subject: AuditSubject) -> str:
        candidates = (
            audit.get("summary"),
            subject.title_zh,
            subject.desc_zh,
            subject.title,
            subject.desc,
        )
        for value in candidates:
            text = " ".join(str(value or "").strip().split())
            if not text:
                continue
            text = text.split("。", 1)[0].split("；", 1)[0].split("，", 1)[0].strip()
            for prefix in ("视频内容为", "视频为", "视频是", "内容为", "内容是", "帖子为", "帖子是"):
                if text.startswith(prefix):
                    text = text[len(prefix):].strip()
                    break
            title = self._normalize_content_title(text, subject.note_id)
            if title:
                return title
        return "社交平台内容"

    def _to_job_rel(self, path_str: str | None, job_root: Path) -> str | None:
        if not path_str:
            return None
        try:
            return Path(path_str).resolve().relative_to(job_root.resolve()).as_posix()
        except (ValueError, OSError):
            return None

    def _normalize_fusion_evidence(self, audit: dict, evidence_items: list[dict] | None = None) -> list[dict]:
        out: list[dict] = []
        if evidence_items:
            for ev in evidence_items:
                if self._normalize_evidence_risk_level(
                    ev.get("evidence_risk_level") or ev.get("risk_level") or ev.get("severity")
                ) == "none":
                    continue
                source = str(ev.get("source") or "")
                modality = str(ev.get("primary_modality") or ev.get("modality") or "")
                if modality == "comment" or source.startswith("comment"):
                    kind = "comment"
                elif modality == "asr" or source.startswith("video_audio"):
                    kind = "audio"
                elif modality == "ocr":
                    kind = "ocr"
                elif modality == "vision" and (source.startswith("video_frame") or source.startswith("video:")):
                    kind = "frame_ref"
                elif modality == "vision" or source.startswith("image"):
                    kind = "image_ref"
                elif source.startswith("video_frame") or source.startswith("video:"):
                    kind = "frame_ref"
                else:
                    kind = "text"
                out.append({
                    "kind": kind,
                    "source": source,
                    "severity": ev.get("severity", ""),
                    "text": ev.get("text") or ev.get("ocr_text") or ev.get("transcript_text") or "",
                    "reason": ev.get("reason", ""),
                    "risk_library_id": ev.get("risk_library_id", ""),
                    "risk_library_label": ev.get("risk_library_label", ""),
                    "start": ev.get("start"),
                    "end": ev.get("end"),
                    "comment_id": ev.get("comment_id", ""),
                    "nickname": ev.get("nickname", ""),
                })
            return out
        for ev in audit.get("evidence", []) or []:
            source = str(ev.get("source", ""))
            if source.startswith("comment"):
                kind = "comment"
            elif source.startswith("video_audio"):
                kind = "audio"
            elif source.startswith("video_ocr"):
                kind = "ocr"
            elif source.startswith("video_frame") or source.startswith("video:"):
                kind = "frame_ref"
            elif source.startswith("image"):
                kind = "image_ref"
            else:
                kind = "text"
            out.append({
                "kind": kind,
                "source": source,
                "severity": ev.get("severity", ""),
                "text": ev.get("text", ""),
                "reason": ev.get("reason", ""),
                "start": ev.get("start"),
                "end": ev.get("end"),
            })
        return out

    def _validate_v2_fusion_contract(
        self, audit: dict, evidence_index: dict, *, visible_evidence_ids: set[str] | None = None,
    ) -> dict:
        if not isinstance(audit, dict):
            raise FusionAuditContractError("fusion response is not a JSON object")
        required_fields = {
            "schema_version",
            "content_title",
            "summary",
            "decision_suggestion",
            "risk_level_suggestion",
            "primary_risk",
            "categories",
            "evidence_items",
            "rule_matches",
        }
        missing_fields = sorted(required_fields - set(audit))
        if missing_fields:
            raise FusionAuditContractError(
                "fusion response is missing fields: " + ", ".join(missing_fields)
            )
        if audit.get("schema_version") != "audit_fusion_v4":
            raise FusionAuditContractError("fusion schema_version must be audit_fusion_v4")
        if not isinstance(audit.get("categories"), list):
            raise FusionAuditContractError("fusion categories must be an array")
        if not isinstance(audit.get("evidence_items"), list):
            raise FusionAuditContractError("fusion evidence_items must be an array")
        if not isinstance(audit.get("rule_matches"), list):
            raise FusionAuditContractError("fusion rule_matches must be an array")
        catalog_ids = {
            str(item.get("evidence_id") or "")
            for item in evidence_index.get("evidence_catalog") or []
            if isinstance(item, dict) and item.get("evidence_id")
        }
        selectable_ids = catalog_ids if visible_evidence_ids is None else catalog_ids & visible_evidence_ids
        comment_decisions = {
            str(item["evidence_id"]): item
            for item in evidence_index.get("evidence_catalog") or []
            if isinstance(item, dict) and str(item.get("evidence_id", "")).startswith("comment:")
            and item.get("rule_id") and item.get("evidence_risk_level") in {"low", "medium", "high"}
        }
        # Completed comment judgments are authoritative input to fusion. Treat
        # any model representation of them as an ID-only selection, ignore
        # returned fields/rule matches, and restore the saved judgment below.
        # Non-comment evidence remains subject to the strict fusion contract.
        audit = {**audit, "evidence_items": [dict(x) if isinstance(x, dict) else x for x in audit["evidence_items"]],
                 "rule_matches": [dict(x) if isinstance(x, dict) else x for x in audit["rule_matches"]]}
        contract_warnings: list[dict] = []
        non_comment_evidence: list[object] = []
        for item in audit["evidence_items"]:
            if not isinstance(item, dict):
                non_comment_evidence.append(item)
                continue
            evidence_id = str(item.get("evidence_id") or "").strip()
            original = comment_decisions.get(evidence_id)
            if original is None:
                non_comment_evidence.append(item)
                continue
            if evidence_id not in selectable_ids:
                # Keep the normal invalid-reference path for model-selected
                # comments that were outside this prompt's visible boundary.
                non_comment_evidence.append(item)
                continue
            returned_fields = sorted(set(item) - {"evidence_id"})
            field_sources = {
                "rule_id": "rule_id",
                "evidence_risk_level": "evidence_risk_level",
                "reason": "reason",
                "risk_score": "risk_score",
                "risk_level": "evidence_risk_level",
                "risk_basis": "reason",
                "exemption_basis": "exemption_basis",
            }
            mutated_fields = sorted(
                key
                for key, source_key in field_sources.items()
                if key in item and item[key] != original.get(source_key, "")
            )
            if item.get("matched_exemption_ids"):
                mutated_fields.append("matched_exemption_ids")
            if returned_fields:
                contract_warnings.append({
                    "code": "FUSION_COMPLETED_COMMENT_FIELDS_IGNORED",
                    "evidence_id": evidence_id,
                    "source": "evidence_item",
                    "fields": returned_fields,
                    "mutated_fields": sorted(set(mutated_fields)),
                })
        audit["evidence_items"] = non_comment_evidence
        allowed_rule_ids = self._stage_rule_ids("fusion_audit")
        legal_matches: list[dict] = []
        exempted_evidence_ids: set[str] = set()
        applied_exemption_ids: list[str] = []
        for raw_match in audit.get("rule_matches") or []:
            if not isinstance(raw_match, dict):
                raise FusionAuditContractError("fusion rule_match is not an object")
            raw_evidence_ids = raw_match.get("evidence_ids")
            if not isinstance(raw_evidence_ids, list):
                raise FusionAuditContractError("fusion evidence_ids must be an array")
            rule_id = str(raw_match.get("rule_id") or "").strip()
            evidence_ids = []
            ignored_comment_ids = False
            for value in raw_evidence_ids:
                evidence_id = str(value or "").strip()
                if evidence_id not in selectable_ids:
                    raise FusionAuditContractError(
                        "fusion rule_match references an invalid evidence_id",
                        invalid_evidence_ids=[evidence_id],
                    )
                original = comment_decisions.get(evidence_id)
                if original is not None:
                    ignored_comment_ids = True
                    mutated_fields = []
                    if rule_id != original["rule_id"]:
                        mutated_fields.append("rule_id")
                    if raw_match.get("matched_exemption_ids"):
                        mutated_fields.append("matched_exemption_ids")
                    contract_warnings.append({
                        "code": "FUSION_COMPLETED_COMMENT_RULE_MATCH_IGNORED",
                        "evidence_id": evidence_id,
                        "source": "rule_match",
                        "fields": sorted(set(raw_match) - {"evidence_ids"}),
                        "mutated_fields": mutated_fields,
                    })
                    continue
                if evidence_id not in evidence_ids:
                    evidence_ids.append(evidence_id)
            if not evidence_ids:
                if ignored_comment_ids:
                    continue
                raise FusionAuditContractError("fusion rule_match has no evidence_ids")
            if rule_id not in allowed_rule_ids:
                raise FusionAuditContractError("fusion rule_match has an invalid rule_id")
            matched_exemption_ids = self._normalize_matched_exemption_ids(
                rule_id,
                raw_match.get("matched_exemption_ids"),
            )
            if matched_exemption_ids:
                exempted_evidence_ids.update(evidence_ids)
                for exemption_id in matched_exemption_ids:
                    if exemption_id not in applied_exemption_ids:
                        applied_exemption_ids.append(exemption_id)
                continue
            legal_matches.append({
                **raw_match,
                "rule_id": rule_id,
                "evidence_ids": evidence_ids,
            })

        match_by_evidence_id: dict[str, dict] = {}
        for match in legal_matches:
            for evidence_id in match["evidence_ids"]:
                match_by_evidence_id.setdefault(evidence_id, match)

        legal_evidence: list[dict] = []
        for raw_item in audit.get("evidence_items") or []:
            if not isinstance(raw_item, dict):
                raise FusionAuditContractError("fusion evidence_item is not an object")
            evidence_id = str(raw_item.get("evidence_id") or "").strip()
            if evidence_id not in selectable_ids:
                raise FusionAuditContractError(
                    "fusion evidence_item references an invalid evidence_id",
                    invalid_evidence_ids=[evidence_id],
                )
            if evidence_id in exempted_evidence_ids:
                continue
            match = match_by_evidence_id.get(evidence_id)
            if match is None:
                raise FusionAuditContractError(
                    "fusion evidence_item has no valid rule/evidence closure"
                )
            risk_level = self._strict_v2_risk_level(
                raw_item.get("evidence_risk_level"),
                field="fusion.evidence_risk_level",
                allow_none=False,
            )
            legal_evidence.append({
                **raw_item,
                "evidence_id": evidence_id,
                "rule_id": match["rule_id"],
                "evidence_risk_level": risk_level,
            })

        # Representative selection never deletes saved comment judgments. These
        # additions come from the full stored catalog, not from model references.
        selected_ids = {item["evidence_id"] for item in legal_evidence}
        for evidence_id, original in comment_decisions.items():
            if evidence_id not in selected_ids:
                comment_rules = (self._stage_rule_ids("comment_audit")
                                 if "/finding:" in evidence_id else allowed_rule_ids)
                if original["rule_id"] not in comment_rules:
                    raise FusionAuditContractError("completed comment has no valid frozen rule")
                legal_evidence.append({key: original.get(key, "") for key in (
                    "evidence_id", "rule_id", "evidence_risk_level", "reason",
                )})
                legal_matches.append({"rule_id": original["rule_id"], "evidence_ids": [evidence_id]})
        retained_ids = {item["evidence_id"] for item in legal_evidence}
        legal_matches = [
            {**match, "evidence_ids": [value for value in match["evidence_ids"] if value in retained_ids]}
            for match in legal_matches
        ]
        legal_matches = [match for match in legal_matches if match["evidence_ids"]]
        decision = str(audit.get("decision_suggestion") or "").strip().lower()
        risk_level = str(audit.get("risk_level_suggestion") or "").strip().lower()
        if decision not in {"pass", "review", "reject"} or risk_level not in {
            "none",
            "low",
            "medium",
            "high",
        }:
            raise FusionAuditContractError("fusion decision/risk enum is invalid")
        declares_pass = decision == "pass" and risk_level == "none"
        declares_risk = decision in {"review", "reject"} and risk_level in {
            "low",
            "medium",
            "high",
        }
        if not declares_pass and not declares_risk:
            raise FusionAuditContractError("fusion decision and risk level are inconsistent")
        if declares_pass and legal_evidence:
            raise FusionAuditContractError("pass/none retained risk evidence")
        if comment_decisions and self._risk_level_rank(risk_level) < max(
            self._risk_level_rank(item["evidence_risk_level"]) for item in comment_decisions.values()
        ):
            raise FusionAuditContractError("fusion cannot understate completed comment risk")
        if declares_risk and not legal_evidence:
            if not applied_exemption_ids:
                raise FusionAuditContractError(
                    "non-pass fusion result has no valid rule/evidence closure"
                )
            decision = "pass"
            risk_level = "none"

        cleaned = {
            **audit,
            "decision_suggestion": decision,
            "risk_level_suggestion": risk_level,
            "evidence_items": legal_evidence,
            "rule_matches": legal_matches,
        }
        if applied_exemption_ids:
            cleaned["matched_exemption_ids"] = applied_exemption_ids
        if contract_warnings:
            cleaned["_fusion_contract_warnings"] = contract_warnings
        for key in ("evidence", "score_breakdown", "category_scores"):
            cleaned.pop(key, None)
        if decision == "pass":
            cleaned["primary_risk"] = ""
            cleaned["categories"] = []
            cleaned["risk_score"] = 0
        return cleaned

    def _normalize_evidence_items(
        self,
        audit: dict,
        subject: AuditSubject,
        evidence_index: dict,
        *,
        comments: list[dict] | None = None,
    ) -> list[dict]:
        raw_items = audit.get("evidence_items") if isinstance(audit.get("evidence_items"), list) else []
        if raw_items:
            items = [item for item in raw_items if isinstance(item, dict)]
        else:
            items = self._legacy_evidence_items(audit)
        comments_by_id = {
            str(comment.get("comment_id") or comment.get("id") or ""): comment
            for comment in (comments if comments is not None else subject.comments)
            if comment.get("comment_id") or comment.get("id")
        }
        catalog_by_id = {
            str(item.get("evidence_id") or ""): item
            for item in evidence_index.get("evidence_catalog") or []
            if item.get("evidence_id")
        }
        normalized: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        for index, item in enumerate(items, start=1):
            initial_modality = self._primary_modality_for_item(item)
            evidence_id = str(item.get("evidence_id") or item.get("id") or f"ev_{initial_modality}_{index:03d}")
            catalog_item = catalog_by_id.get(evidence_id)
            if catalog_by_id and not catalog_item:
                continue
            enriched = {**(catalog_item or {}), **item}
            source = str(enriched.get("source") or "").strip()
            primary_modality = self._primary_modality_for_item(enriched)
            enriched["evidence_id"] = evidence_id
            enriched["id"] = evidence_id
            enriched["primary_modality"] = primary_modality
            enriched["modality"] = primary_modality
            enriched["source"] = source or self._default_source_for_modality(primary_modality)
            if self._is_ruleset_v2():
                rule_id = self._normalize_stage_rule_id(
                    enriched.get("rule_id"),
                    "comment_audit" if "/finding:" in evidence_id else "fusion_audit",
                )
                if rule_id:
                    enriched["rule_id"] = rule_id
                else:
                    continue
                matched_exemption_ids = self._normalize_matched_exemption_ids(
                    rule_id,
                    enriched.get("matched_exemption_ids"),
                )
                if matched_exemption_ids:
                    continue
                enriched.pop("matched_exemption_ids", None)
            self._fill_original_evidence(enriched, subject, comments_by_id, evidence_index)
            enriched["evidence_risk_level"] = self._normalize_evidence_risk_level(
                enriched.get("evidence_risk_level")
                or enriched.get("risk_level")
                or enriched.get("severity")
            )
            if enriched["evidence_risk_level"] == "none":
                continue
            signature = (
                primary_modality,
                evidence_id if "/finding:" in evidence_id else str(enriched.get("source") or ""),
                self._compact_signature(enriched.get("text") or enriched.get("ocr_text") or enriched.get("visual_context") or ""),
            )
            if signature in seen:
                continue
            seen.add(signature)
            normalized.append(enriched)
        return normalized

    def _risk_from_evidence_items(self, evidence_items: list[dict]) -> dict:
        max_level = "none"
        for item in evidence_items:
            if not isinstance(item, dict):
                continue
            level = self._normalize_evidence_risk_level(
                item.get("evidence_risk_level")
                or item.get("risk_level")
                or item.get("severity")
            )
            if self._risk_level_rank(level) > self._risk_level_rank(max_level):
                max_level = level
        return {
            "risk_level": max_level,
            "risk_score": self._risk_score_for_level(max_level),
            "decision": self._decision_for_level(max_level),
        }

    def _category_labels_from_evidence_items(self, evidence_items: list[dict]) -> list[str]:
        labels = []
        for item in evidence_items:
            if not isinstance(item, dict):
                continue
            label = str(
                item.get("risk_library_label")
                or item.get("risk_type")
                or item.get("risk_library_id")
                or ""
            ).strip()
            if label and label not in labels:
                labels.append(label)
        return labels

    @staticmethod
    def _normalize_evidence_risk_level(value) -> str:
        text = str(value or "").strip().lower()
        aliases = {
            "high": "high",
            "高危": "high",
            "medium": "medium",
            "中危": "medium",
            "mid": "medium",
            "low": "low",
            "低危": "low",
            "待复核": "low",
            "review": "low",
            "none": "none",
            "pass": "none",
            "无风险": "none",
            "未命中": "none",
        }
        return aliases.get(text, "none")

    @staticmethod
    def _strict_v2_risk_level(
        value,
        *,
        field: str,
        allow_none: bool,
    ) -> str:
        level = str(value or "").strip().lower()
        allowed = {"low", "medium", "high"}
        if allow_none:
            allowed.add("none")
        if level not in allowed:
            raise FusionAuditContractError(f"{field} is missing or invalid")
        return level

    @staticmethod
    def _risk_level_rank(level: str) -> int:
        return {"none": 0, "low": 1, "medium": 2, "high": 3}.get(str(level or ""), 0)

    @staticmethod
    def _risk_score_for_level(level: str) -> int:
        return {"high": 80, "medium": 60, "low": 40, "none": 0}.get(str(level or ""), 0)

    @staticmethod
    def _decision_for_level(level: str) -> str:
        if level == "high":
            return "reject"
        if level in {"medium", "low"}:
            return "review"
        return "pass"

    def _text_inference_options(self, stage: str) -> dict:
        """Use the verified task snapshot; historical jobs retain their defaults."""
        if stage == "comment_audit":
            options = {"max_tokens": settings.comment_audit_max_tokens,
                       "model": settings.qwen_text_model, "enable_thinking": False}
        elif stage == "fusion_audit":
            options = {"max_tokens": settings.fusion_max_tokens, "enable_thinking": False,
                       "request_timeout": max(1, settings.fusion_request_timeout)}
        else:
            raise ValueError("unsupported text inference stage")
        profile = getattr(self, "prompt_profile_snapshot", {}) or {}
        overrides = profile.get("inference_settings", {}).get(stage, {})
        for key in ("model", "max_tokens", "enable_thinking", "request_timeout"):
            if key in overrides:
                options[key] = overrides[key]
        return options

    def _run_fusion_audit(self, note_id: str, prompt: str, *, contract_validator=None) -> dict:
        authoritative_m3 = bool(getattr(self, "authoritative_m3", False))
        retries = min(1, max(0, settings.fusion_timeout_retries))
        attempts = retries + 1
        request_prompt = prompt
        diagnostic_refs = []
        inference_options = self._text_inference_options("fusion_audit")
        timeout = inference_options["request_timeout"]
        for attempt in range(1, attempts + 1):
            job_store.log(
                self.job_id,
                f"笔记 {note_id}：融合模型调用 {attempt}/{attempts} 开始，"
                f"prompt_chars={len(request_prompt)}，max_tokens={inference_options['max_tokens']}，"
                f"thinking={'on' if inference_options['enable_thinking'] else 'off'}，timeout={timeout}s",
            )
            started_at = perf_counter()
            try:
                audit = self.qwen.audit_text(
                    request_prompt,
                    **inference_options,
                )
            except Exception as exc:
                elapsed = perf_counter() - started_at
                if not self._is_timeout_error(exc):
                    job_store.log(
                        self.job_id,
                        f"笔记 {note_id}：融合模型调用 {attempt}/{attempts} 失败，"
                        f"耗时={elapsed:.1f}s，error={exc}",
                    )
                    if authoritative_m3:
                        raise AuditProviderCallError(
                            "text Provider request failed"
                        ) from exc
                    raise
                if attempt < attempts and not isinstance(exc, QwenTimeoutError):
                    job_store.log(
                        self.job_id,
                        f"笔记 {note_id}：融合模型调用 {attempt}/{attempts} 超时，"
                        f"耗时={elapsed:.1f}s，将重试一次",
                    )
                    continue
                job_store.log(
                    self.job_id,
                    f"笔记 {note_id}：融合模型调用 {attempt}/{attempts} 超时，"
                    f"耗时={elapsed:.1f}s，重试次数已用尽",
                )
                if authoritative_m3:
                    raise AuditProviderCallError(
                        "text Provider request timed out"
                    ) from exc
                raise FusionAuditTimeoutError(
                    f"连续 {2 if isinstance(exc, QwenTimeoutError) else attempts} 次调用超时，单次上限 {timeout}s"
                ) from exc

            try:
                if contract_validator is not None:
                    audit = contract_validator(audit)
            except FusionAuditContractError as exc:
                elapsed = perf_counter() - started_at
                diagnostic_dir = settings.outputs_dir / self.job_id / "assets" / note_id / "fusion_failures"
                try:
                    valid_ids = sorted(self._fusion_visible_ids(prompt))
                except (ValueError, IndexError, TypeError):
                    valid_ids = []
                capture = getattr(self.qwen, "last_raw_response", None)
                raw_response = capture() if callable(capture) else None
                diagnostic = {
                    "attempt": attempt, "error": str(exc),
                    "invalid_evidence_ids": exc.invalid_evidence_ids,
                    "valid_evidence_ids": valid_ids,
                    "request_prompt": request_prompt,
                    "raw_provider_response": raw_response,
                    "parsed_response": audit,
                }
                # Exclusive creation retains earlier evidence even if timestamps collide.
                diagnostic_path = diagnostic_dir / f"attempt-{attempt}-{time_ns()}.json"
                with audit_storage_write():
                    diagnostic_dir.mkdir(parents=True, exist_ok=True)
                    with diagnostic_path.open("x", encoding="utf-8") as handle:
                        diagnostic_path.chmod(0o600)
                        json.dump(diagnostic, handle, ensure_ascii=False, indent=2)
                diagnostic_refs.append({
                    "note_id": note_id, "attempt": attempt, "error_code": "fusion_contract_invalid",
                    "path": str(diagnostic_path.relative_to(settings.outputs_dir / self.job_id)),
                    "sha256": hashlib.sha256(diagnostic_path.read_bytes()).hexdigest(),
                })
                exc.diagnostic_refs = list(diagnostic_refs)
                job_store.log(
                    self.job_id,
                    f"笔记 {note_id}：融合模型调用 {attempt}/{attempts} contract-invalid，"
                    f"耗时={elapsed:.1f}s，error={exc}",
                )
                if attempt < attempts:
                    previous_output = (
                        {
                            key: audit[key]
                            for key in (
                                "schema_version", "content_title", "summary",
                                "decision_suggestion", "risk_level_suggestion",
                                "primary_risk", "categories", "evidence_items",
                                "rule_matches",
                            )
                            if key in audit
                        }
                        if isinstance(audit, dict)
                        else audit
                    )
                    request_prompt = prompt + "\n上次输出未通过程序校验，请仅纠正合同错误并返回完整 JSON：\n" + json.dumps({
                        "error": str(exc),
                        "invalid_evidence_ids": exc.invalid_evidence_ids,
                        "allowed_evidence_ids": valid_ids,
                        "comment_evidence_contract": (
                            "comment: 开头的证据属于已完成审核；evidence_items 中只能保留 evidence_id，"
                            "不要为评论输出 rule_matches、等级、规则、依据或豁免。"
                        ),
                        "non_comment_evidence_contract": (
                            "image:/ocr:/asr: 等非评论证据必须保留 evidence_id、"
                            "evidence_risk_level（low/medium/high）和 reason，并在 rule_matches 中"
                            "使用允许的 rule_id 建立闭环；保留上次已经正确的非评论字段。"
                            "标题和正文同样遵循此规则；无风险背景不得填入 evidence_items。"
                            "审核缺口不是风险证据；没有已确认违规时两个证据数组留空，"
                            "仅在 summary 说明缺口，程序会据实际记录标记部分完成和人工复核。"
                        ),
                        "previous_output": previous_output,
                    }, ensure_ascii=False)
                    continue
                if authoritative_m3:
                    raise AuditProviderCallError(
                        "text Provider response violated the audit contract"
                    ) from exc
                raise

            contract_warnings = (
                audit.get("_fusion_contract_warnings")
                if isinstance(audit, dict)
                and isinstance(audit.get("_fusion_contract_warnings"), list)
                else []
            )
            if contract_warnings:
                warning_ids = sorted({
                    str(item.get("evidence_id") or "")
                    for item in contract_warnings
                    if isinstance(item, dict) and item.get("evidence_id")
                })
                job_store.log(
                    self.job_id,
                    f"笔记 {note_id}：已忽略融合模型对已完成评论审核的重复字段，"
                    f"warnings={len(contract_warnings)}，evidence_ids={warning_ids}",
                    stage="analysis",
                    level="warning",
                )
            elapsed = perf_counter() - started_at
            llm_meta = (
                audit.get("_llm_meta")
                if isinstance(audit, dict) and isinstance(audit.get("_llm_meta"), dict)
                else {}
            )
            provider = str(
                llm_meta.get("provider")
                or (
                    "remote_openai_compatible"
                    if settings.use_remote_llm
                    else "dashscope_openai_compatible"
                )
            )
            if authoritative_m3:
                audit["_provider_provenance"] = {
                    "provider": provider,
                    "model": str(llm_meta.get("model") or settings.qwen_text_model),
                    "prompt_sha256": hashlib.sha256(request_prompt.encode("utf-8")).hexdigest(),
                    "prompt_version": self.prompt_set.prompt_version,
                }
            job_store.log(
                self.job_id,
                f"笔记 {note_id}：融合模型调用 {attempt}/{attempts} 完成，"
                f"耗时={elapsed:.1f}s，finish_reason={llm_meta.get('finish_reason', 'unknown')}，"
                f"input_tokens={llm_meta.get('prompt_tokens', 'unknown')}，"
                f"output_tokens={llm_meta.get('completion_tokens', 'unknown')}，"
                f"total_tokens={llm_meta.get('total_tokens', 'unknown')}",
            )
            return audit

        raise FusionAuditTimeoutError("融合模型调用未执行")

    @staticmethod
    def _is_timeout_error(exc: BaseException) -> bool:
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, (TimeoutError, requests.exceptions.Timeout)):
                return True
            message = str(current).lower()
            if "timed out" in message or "timeout" in message:
                return True
            current = current.__cause__ or current.__context__
        return False

    def _recover_truncated_fusion_audit(self, audit: dict) -> dict:
        if not isinstance(audit, dict):
            return {}
        raw_response = str(audit.get("raw_response") or "")
        if not raw_response or audit.get("evidence_items") or audit.get("rule_matches"):
            return audit
        recovered = dict(audit)
        recovered["schema_version"] = self._extract_json_string_field(raw_response, "schema_version") or "audit_fusion_v3"
        for key in (
            "content_title",
            "summary",
            "decision_suggestion",
            "risk_level_suggestion",
            "primary_risk",
        ):
            value = self._extract_json_string_field(raw_response, key)
            if value:
                recovered[key] = value
        categories = self._extract_json_array_field(raw_response, "categories")
        if isinstance(categories, list):
            recovered["categories"] = categories
        evidence_items = self._extract_json_array_field(raw_response, "evidence_items")
        if isinstance(evidence_items, list):
            recovered["evidence_items"] = [item for item in evidence_items if isinstance(item, dict)]
        rule_matches = self._extract_json_array_field(raw_response, "rule_matches")
        if isinstance(rule_matches, list):
            recovered["rule_matches"] = [item for item in rule_matches if isinstance(item, dict)]
        return recovered

    @staticmethod
    def _extract_json_string_field(text: str, key: str) -> str:
        marker = f'"{key}"'
        start = text.find(marker)
        if start < 0:
            return ""
        colon = text.find(":", start + len(marker))
        if colon < 0:
            return ""
        decoder = json.JSONDecoder()
        try:
            value, _ = decoder.raw_decode(text[colon + 1:].lstrip())
        except json.JSONDecodeError:
            return ""
        return str(value) if isinstance(value, str) else ""

    @staticmethod
    def _extract_json_array_field(text: str, key: str) -> list | None:
        marker = f'"{key}"'
        start = text.find(marker)
        if start < 0:
            return None
        colon = text.find(":", start + len(marker))
        if colon < 0:
            return None
        array_start = text.find("[", colon)
        if array_start < 0:
            return None
        depth = 0
        in_string = False
        escaped = False
        for pos in range(array_start, len(text)):
            ch = text[pos]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[array_start:pos + 1])
                    except json.JSONDecodeError:
                        return None
                    return value if isinstance(value, list) else None
        return None

    def _legacy_evidence_items(self, audit: dict) -> list[dict]:
        items: list[dict] = []
        for index, ev in enumerate(audit.get("evidence", []) or [], start=1):
            if not isinstance(ev, dict):
                continue
            source = str(ev.get("source") or "")
            modality = self._modality_from_source(source)
            items.append({
                "evidence_id": f"ev_{modality}_{index:03d}",
                "primary_modality": modality,
                "source": source,
                "text": ev.get("text", ""),
                "reason": ev.get("reason", ""),
                "severity": ev.get("severity", ""),
                "start": ev.get("start"),
                "end": ev.get("end"),
            })
        return items

    @staticmethod
    def _primary_modality_for_item(item: dict) -> str:
        value = str(item.get("primary_modality") or item.get("modality") or "").lower().strip()
        source = str(item.get("source") or "").lower()
        visual_elements = item.get("visual_elements") if isinstance(item.get("visual_elements"), list) else []
        has_ocr_text = bool(str(item.get("ocr_text") or item.get("ocr_text_zh") or "").strip())
        has_textual_image_evidence = (
            (source.startswith("image") or source.startswith("video_frame") or source.startswith("video:"))
            and bool(str(item.get("text") or "").strip())
            and not visual_elements
        )
        if value == "vision" and (has_ocr_text or has_textual_image_evidence):
            return "ocr"
        if value in {"text", "ocr", "asr", "vision", "comment"}:
            return value
        if has_ocr_text:
            return "ocr"
        return AuditPipeline._modality_from_source(str(item.get("source") or ""))

    @staticmethod
    def _modality_from_source(source: str) -> str:
        text = str(source or "").lower()
        if text.startswith("comment"):
            return "comment"
        if text.startswith("video_audio") or text.startswith("audio"):
            return "asr"
        if text.startswith("image") or text.startswith("video_frame") or text.startswith("video:"):
            return "vision"
        if text.startswith("title") or text.startswith("desc"):
            return "text"
        return "text"

    @staticmethod
    def _default_source_for_modality(modality: str) -> str:
        return {
            "text": "title",
            "ocr": "image",
            "asr": "video_audio",
            "comment": "comment",
            "vision": "image",
        }.get(modality, "title")

    def _fill_original_evidence(
        self,
        item: dict,
        subject: AuditSubject,
        comments_by_id: dict[str, dict],
        evidence_index: dict,
    ) -> None:
        source = str(item.get("source") or "")
        if source == "title":
            item.setdefault("source_label", "标题")
            item["text"] = subject.title
            if subject.title_zh:
                item["translation_zh"] = subject.title_zh
        elif source == "desc":
            item.setdefault("source_label", "正文")
            item["text"] = subject.desc
            if subject.desc_zh:
                item["translation_zh"] = subject.desc_zh
        elif source.startswith("comment"):
            comment_id = str(item.get("comment_id") or "").strip()
            if not comment_id and ":" in source:
                comment_id = source.split(":", 1)[1].strip()
            comment = comments_by_id.get(comment_id) or {}
            if comment_id:
                item["comment_id"] = comment_id
            if comment:
                item["nickname"] = str(comment.get("nickname") or item.get("nickname") or "")
                if item.get("evidence_kind") != "media":
                    item["text"] = str(comment.get("content") or item.get("text") or "")
            item.setdefault("source_label", "评论")
        elif source.startswith("image"):
            image = self._match_image_unit(evidence_index, source)
            if image:
                item.setdefault("source_label", f"图片 {image.get('index', '')}".strip())
                item.setdefault("asset_rel", image.get("asset_rel") or "")
                if image.get("ocr_text") or image.get("ocr_text_zh"):
                    item.setdefault("ocr_text", image.get("ocr_text") or "")
                    item.setdefault("ocr_text_zh", image.get("ocr_text_zh") or "")
            if item.get("primary_modality") == "ocr":
                item["text"] = item.get("ocr_text_zh") or item.get("ocr_text") or item.get("text") or ""
        elif source.startswith("video_frame") or source.startswith("video:"):
            frame = self._match_frame_unit(evidence_index, source)
            if frame:
                item.setdefault("asset_rel", frame.get("asset_rel") or "")
                item.setdefault("frame_id", frame.get("frame_id") or "")
                item.setdefault("timestamp", frame.get("timestamp"))
                item.setdefault("ocr_text", frame.get("ocr_text") or "")
                item.setdefault("ocr_text_zh", frame.get("ocr_text_zh") or "")
            if item.get("primary_modality") == "ocr":
                item["text"] = item.get("ocr_text_zh") or item.get("ocr_text") or item.get("text") or ""
        if item.get("primary_modality") == "ocr" and item.get("asset_rel"):
            supporting = item.get("supporting_modalities")
            if not isinstance(supporting, list):
                supporting = []
            if "vision" not in supporting:
                supporting.append("vision")
            item["supporting_modalities"] = supporting

    @staticmethod
    def _match_image_unit(evidence_index: dict, source: str) -> dict:
        for image in evidence_index.get("image_units") or []:
            if str(image.get("source") or "") == source or str(image.get("evidence_id") or "") == source:
                return image
        return {}

    @staticmethod
    def _match_frame_unit(evidence_index: dict, source: str) -> dict:
        for frame in evidence_index.get("timeline_frames") or []:
            if source in {str(frame.get("source") or ""), str(frame.get("video_frame_source") or "")}:
                return frame
        timestamp = AuditPipeline._source_timestamp(source)
        if timestamp is None:
            return {}
        for frame in evidence_index.get("timeline_frames") or []:
            try:
                if abs(float(frame.get("timestamp")) - timestamp) < 0.25:
                    return frame
            except (TypeError, ValueError):
                continue
        return {}

    @staticmethod
    def _source_timestamp(source: str) -> float | None:
        if ":" not in source:
            return None
        tail = source.rsplit(":", 1)[-1]
        if "-" in tail:
            tail = tail.split("-", 1)[0]
        try:
            return float(tail)
        except ValueError:
            return None

    @staticmethod
    def _compact_signature(value) -> str:
        return "".join(str(value or "").split()).lower()[:120]

    def _normalize_rule_matches(self, audit: dict) -> list[dict]:
        values = audit.get("rule_matches") if isinstance(audit.get("rule_matches"), list) else []
        out: list[dict] = []
        allowed_rule_ids = self._stage_rule_ids("fusion_audit")
        comment_rules = self._stage_rule_ids("comment_audit")
        comment_findings = {
            str(item.get("evidence_id") or item.get("id") or ""): item.get("rule_id")
            for item in audit.get("evidence_items", []) if isinstance(item, dict)
            and str(item.get("evidence_id") or item.get("id") or "").startswith("comment:")
            and "/finding:" in str(item.get("evidence_id") or item.get("id") or "")
            and item.get("rule_id") in comment_rules
        }
        for item in values:
            if not isinstance(item, dict):
                continue
            rule_id = str(item.get("rule_id") or item.get("id") or "").strip()
            if not rule_id:
                continue
            evidence_ids = item.get("evidence_ids") if isinstance(item.get("evidence_ids"), list) else []
            if self._is_ruleset_v2() and rule_id not in allowed_rule_ids:
                # Only program-restored comment findings may use comment-only
                # rules; this does not widen the fusion model's rule allowlist.
                evidence_ids = [value for value in evidence_ids if comment_findings.get(str(value)) == rule_id]
                if not evidence_ids:
                    continue
            if self._normalize_matched_exemption_ids(
                rule_id,
                item.get("matched_exemption_ids"),
            ):
                continue
            out.append({
                "rule_id": rule_id,
                "rule_name": str(item.get("rule_name") or item.get("rule") or ""),
                "modality": str(item.get("modality") or item.get("source") or ""),
                "evidence_ids": [str(value) for value in evidence_ids if str(value).strip()],
                "confidence": str(item.get("confidence") or ""),
                "features": item.get("features") if isinstance(item.get("features"), list) else [],
            })
        return out

    def _infer_rule_matches_from_evidence_items(self, evidence_items: list[dict]) -> list[dict]:
        if self._is_ruleset_v2():
            allowed_rule_ids = self._stage_rule_ids("fusion_audit")
            matches = []
            for item in evidence_items:
                if not isinstance(item, dict):
                    continue
                rule_id = str(item.get("rule_id") or "").strip()
                evidence_id = str(item.get("evidence_id") or item.get("id") or "").strip()
                comment_finding = (evidence_id.startswith("comment:") and "/finding:" in evidence_id
                                   and (item.get("primary_modality") or item.get("modality")) == "comment")
                rules = self._stage_rule_ids("comment_audit") if comment_finding else allowed_rule_ids
                if rule_id not in rules or not evidence_id:
                    continue
                matches.append({
                    "rule_id": rule_id,
                    "rule_name": "",
                    "modality": str(item.get("primary_modality") or item.get("modality") or ""),
                    "evidence_ids": [evidence_id],
                    "confidence": str(item.get("confidence") or ""),
                    "features": item.get("features") if isinstance(item.get("features"), list) else [],
                })
            return matches
        rules = self._active_scoring_rules()
        if not rules:
            return []
        by_source: dict[str, list[dict]] = {}
        for rule in rules:
            source = str(rule.get("source") or "").strip()
            if source:
                by_source.setdefault(source, []).append(rule)
        matches: list[dict] = []
        for item in evidence_items:
            if not isinstance(item, dict):
                continue
            modality = str(item.get("primary_modality") or item.get("modality") or "").strip()
            evidence_id = str(item.get("evidence_id") or item.get("id") or "").strip()
            if not modality or not evidence_id:
                continue
            candidates = by_source.get(modality) or []
            if not candidates:
                continue
            library_id = str(item.get("risk_library_id") or item.get("library_id") or "").strip()
            selected = None
            if library_id:
                selected = next(
                    (
                        rule for rule in candidates
                        if str(rule.get("library_id") or "") == library_id
                    ),
                    None,
                )
            selected = selected or candidates[0]
            matches.append({
                "rule_id": str(selected.get("id") or selected.get("rule_id") or ""),
                "rule_name": str(selected.get("label") or selected.get("rule") or ""),
                "modality": modality,
                "evidence_ids": [evidence_id],
                "confidence": str(item.get("confidence") or ""),
                "features": item.get("features") if isinstance(item.get("features"), list) else [],
            })
        return [match for match in matches if match.get("rule_id")]

    def _score_rule_matches(self, rule_matches: list[dict]) -> dict:
        rules = self._active_scoring_rules()
        rule_by_id = {str(rule.get("id") or rule.get("rule_id") or ""): rule for rule in rules}
        thresholds = self._active_thresholds()
        merged: dict[str, dict] = {}
        for match in rule_matches:
            rule_id = str(match.get("rule_id") or "")
            rule = rule_by_id.get(rule_id)
            if not rule:
                continue
            row = merged.setdefault(rule_id, {
                "rule_id": rule_id,
                "rule": str(rule.get("label") or rule.get("rule") or rule_id),
                "category": str(rule.get("category") or rule.get("library_id") or ""),
                "library_id": str(rule.get("library_id") or ""),
                "modality": str(rule.get("source") or match.get("modality") or ""),
                "source": str(rule.get("source") or match.get("modality") or ""),
                "score": self._normalize_risk_score(rule.get("score"), "none"),
                "score_policy": "once_per_rule",
                "evidence_ids": [],
            })
            for evidence_id in match.get("evidence_ids") or []:
                if evidence_id not in row["evidence_ids"]:
                    row["evidence_ids"].append(evidence_id)
        score_breakdown = list(merged.values())
        category_totals: dict[str, int] = {}
        for row in score_breakdown:
            category = row["category"] or row["library_id"] or "风险类别"
            category_totals[category] = min(100, category_totals.get(category, 0) + int(row["score"] or 0))
        category_scores = [
            {
                "category": category,
                "score": score,
                "level": self._level_from_score(score, thresholds),
            }
            for category, score in sorted(category_totals.items(), key=lambda item: item[1], reverse=True)
        ]
        risk_score = max(category_totals.values(), default=0)
        risk_level = self._level_from_score(risk_score, thresholds)
        decision = "reject" if risk_level == "high" else ("review" if risk_level in {"medium", "low"} else "pass")
        return {
            "score_breakdown": score_breakdown,
            "category_scores": category_scores,
            "risk_score": risk_score,
            "risk_level": risk_level,
            "decision": decision,
        }

    def _active_scoring_rules(self) -> list[dict]:
        rules = self.rule_snapshot.get("scoring_rules") if isinstance(self.rule_snapshot, dict) else []
        return [rule for rule in (rules or []) if isinstance(rule, dict)]

    @staticmethod
    def _rule_matches_for_evidence_ids(rule_matches: list[dict], evidence_ids: set[str]) -> list[dict]:
        if not evidence_ids:
            return []
        out = []
        for match in rule_matches:
            matched_ids = [
                str(value)
                for value in match.get("evidence_ids") or []
                if str(value) in evidence_ids
            ]
            if matched_ids:
                out.append({**match, "evidence_ids": matched_ids})
        return out

    def _active_thresholds(self) -> dict:
        incoming = self.rule_snapshot.get("thresholds") if isinstance(self.rule_snapshot, dict) else {}
        thresholds = dict(DEFAULT_THRESHOLDS)
        if isinstance(incoming, dict):
            for key in thresholds:
                try:
                    thresholds[key] = int(incoming.get(key, thresholds[key]))
                except (TypeError, ValueError):
                    pass
        return thresholds

    @staticmethod
    def _level_from_score(score: int, thresholds: dict) -> str:
        if score >= int(thresholds.get("high", 80)):
            return "high"
        if score >= int(thresholds.get("medium", 60)):
            return "medium"
        if score >= int(thresholds.get("review", 40)):
            return "low"
        return "none"

    @staticmethod
    def _normalize_risk_score(score, risk_level: str = "unknown") -> int:
        try:
            return max(0, min(100, int(float(score))))
        except (TypeError, ValueError):
            fallback = {
                "high": 85,
                "medium": 65,
                "low": 40,
                "none": 0,
                "pass": 0,
            }
            return fallback.get(str(risk_level or "").lower(), 0)

    def _normalize_category_scores(
        self,
        category_scores,
        categories,
        risk_score: int,
        risk_level: str,
    ) -> list[dict]:
        if isinstance(category_scores, list):
            out = []
            for item in category_scores:
                if not isinstance(item, dict):
                    continue
                category = str(item.get("category") or "").strip()
                if not category:
                    continue
                out.append({
                    "category": category,
                    "score": self._normalize_risk_score(item.get("score"), item.get("level") or risk_level),
                    "level": str(item.get("level") or risk_level or "unknown"),
                })
            if out:
                return sorted(out, key=lambda item: item["score"], reverse=True)
        if not isinstance(categories, list):
            categories = [str(categories)] if categories else []
        clean_categories = [str(category).strip() for category in categories if str(category).strip()]
        if clean_categories:
            return [{
                "category": clean_categories[0],
                "score": risk_score,
                "level": str(risk_level or "unknown"),
            }]
        return []

    def _collect_risk_frames(
        self,
        video_results: list[dict],
        job_root: Path,
        decision: str = "review",
        risk_level: str = "unknown",
        risk_evidence: list[dict] | None = None,
        audit_summary: str = "",
    ) -> list[dict]:
        if str(decision).lower() == "pass" or str(risk_level).lower() == "none":
            return []
        frame_reasons = self._frame_evidence_reasons(risk_evidence or [])
        frames_out: list[dict] = []
        for video_idx, video in enumerate(video_results):
            timeline_by_id = {
                str(frame.get("frame_id") or ""): frame
                for frame in video.get("timeline_frames") or video.get("frames") or []
            }
            for segment in video.get("segment_reviews") or []:
                analysis = segment.get("analysis") or {}
                for risk in analysis.get("visual_risks") or []:
                    for frame_id in risk.get("frame_ids") or []:
                        frame = timeline_by_id.get(str(frame_id)) or {}
                        reason = (
                            self._matching_frame_reason(frame, frame_reasons)
                            or risk.get("reason", "")
                        )
                        frames_out.append({
                            "video_index": video.get("index", video_idx),
                            "frame_index": frame.get("frame_index", frame.get("index")),
                            "frame_id": frame_id,
                            "timestamp": frame.get("timestamp"),
                            "frame_number": frame.get("frame_number"),
                            "severity": risk.get("risk_level", ""),
                            "risk_score": risk.get("score", 0),
                            "risk_library_id": risk.get("risk_library_id", ""),
                            "risk_library_label": risk.get("risk_library_label", ""),
                            "risk_type": risk.get("risk_type", ""),
                            "reason": reason,
                            "analysis_result": reason,
                            "visual_summary": analysis.get("segment_summary", ""),
                            "ocr_text": frame.get("ocr_text", ""),
                            "ocr_text_zh": frame.get("ocr_text_zh", ""),
                            "asset_rel": frame.get("asset_rel") or self._to_job_rel(frame.get("path"), job_root),
                            "review_sheet_rel": segment.get("asset_rel"),
                            "segment_id": segment.get("segment_id"),
                        })
            for precise in video.get("precise_sheets", []) or []:
                analysis = precise.get("analysis") or {}
                precise_frames = precise.get("frames") or []
                for item in analysis.get("risk_items") or []:
                    if not isinstance(item, dict):
                        continue
                    precise_frame_id = str(item.get("precise_frame_id") or "")
                    matched_frame = next((frame for frame in precise_frames if str(frame.get("frame_id")) == precise_frame_id), {})
                    timestamp = item.get("timestamp", matched_frame.get("timestamp", precise.get("center_timestamp")))
                    reason = (
                        self._matching_frame_reason({"timestamp": timestamp}, frame_reasons)
                        or item.get("reason", "")
                        or item.get("evidence", "")
                    )
                    frames_out.append({
                        "video_index": video.get("index", video_idx),
                        "frame_index": matched_frame.get("index"),
                        "timestamp": timestamp,
                        "frame_number": matched_frame.get("frame_number"),
                        "severity": item.get("severity", ""),
                        "risk_type": item.get("risk_type", ""),
                        "evidence": item.get("evidence", ""),
                        "reason": reason,
                        "analysis_result": reason,
                        "visual_summary": analysis.get("visual_summary", ""),
                        "ocr_text": "",
                        "ocr_text_zh": "",
                        "asset_rel": precise.get("asset_rel"),
                        "frame_asset_rel": matched_frame.get("asset_rel"),
                        "precise_sheet_id": precise.get("precise_sheet_id"),
                        "moment_id": precise.get("moment_id"),
                        "precise_frame_id": precise_frame_id,
                    })
            for frame_idx, frame in enumerate(video.get("frames", []) or [], start=1):
                risk_items = frame.get("risk_items") or []
                if not risk_items:
                    continue
                top = max(risk_items, key=lambda r: _severity_rank(r.get("severity")))
                analysis_result = (
                    self._video_frame_summary(audit_summary)
                    or self._matching_frame_reason(frame, frame_reasons)
                    or top.get("reason", "")
                    or top.get("evidence", "")
                )
                frames_out.append({
                    "video_index": video.get("index", video_idx),
                    "frame_index": frame.get("frame_index", frame_idx),
                    "timestamp": frame.get("timestamp"),
                    "frame_number": frame.get("frame_number"),
                    "severity": top.get("severity", ""),
                    "risk_type": top.get("risk_type", ""),
                    "evidence": top.get("evidence", ""),
                    "reason": analysis_result,
                    "analysis_result": analysis_result,
                    "visual_summary": frame.get("visual_summary", ""),
                    "ocr_text": frame.get("ocr_text", "") or self._first_external_ocr_value(frame, "text"),
                    "ocr_text_zh": frame.get("ocr_text_zh", "") or self._first_external_ocr_value(frame, "text_zh"),
                    "ocr_engine": frame.get("ocr_engine", "") or self._first_external_ocr_value(frame, "engine"),
                    "ocr_error": frame.get("ocr_error", ""),
                    "asset_rel": self._to_job_rel(frame.get("path"), job_root),
                })
        frames_out.sort(key=lambda f: _severity_rank(f.get("severity")), reverse=True)
        return frames_out

    @staticmethod
    def _frame_evidence_reasons(risk_evidence: list[dict]) -> list[dict]:
        out: list[dict] = []
        for ev in risk_evidence:
            if ev.get("kind") != "frame_ref":
                continue
            reason = str(ev.get("reason") or ev.get("text") or "").strip()
            if not reason:
                continue
            source = str(ev.get("source") or "")
            timestamp = None
            if source.startswith("video_frame:"):
                try:
                    timestamp = float(source.split(":", 1)[1])
                except ValueError:
                    timestamp = None
            if timestamp is None and ev.get("start") not in (None, ""):
                try:
                    timestamp = float(ev.get("start"))
                except (TypeError, ValueError):
                    timestamp = None
            out.append({"timestamp": timestamp, "reason": reason})
        return out

    @staticmethod
    def _matching_frame_reason(frame: dict, frame_reasons: list[dict]) -> str:
        if not frame_reasons:
            return ""
        timestamp = frame.get("timestamp")
        try:
            timestamp_value = float(timestamp)
        except (TypeError, ValueError):
            timestamp_value = None
        if timestamp_value is None:
            return str(frame_reasons[0].get("reason") or "")
        nearest: tuple[float, str] | None = None
        for item in frame_reasons:
            reason = str(item.get("reason") or "")
            item_ts = item.get("timestamp")
            if item_ts is None:
                if nearest is None:
                    nearest = (0.75, reason)
                continue
            distance = abs(timestamp_value - float(item_ts))
            if nearest is None or distance < nearest[0]:
                nearest = (distance, reason)
        if nearest and nearest[0] <= 0.75:
            return nearest[1]
        return ""

    @staticmethod
    def _video_frame_summary(summary: str) -> str:
        text = str(summary or "").strip()
        if not text:
            return ""
        markers = ("视频关键帧", "关键帧", "OCR", "字幕", "画面文字")
        return text if any(marker in text for marker in markers) else ""

    @staticmethod
    def _first_external_ocr_value(frame: dict, key: str) -> str:
        for item in frame.get("external_ocr") or []:
            value = item.get(key)
            if value:
                return str(value)
        return ""

    def _collect_risk_images(self, image_analyses: list[dict], job_root: Path) -> list[dict]:
        images_out: list[dict] = []
        for img in image_analyses:
            risk_items = img.get("risk_items") or []
            if not risk_items:
                continue
            top = max(risk_items, key=lambda r: _severity_rank(r.get("severity")))
            images_out.append({
                "severity": top.get("severity", ""),
                "risk_library_id": top.get("risk_library_id", ""),
                "risk_library_label": top.get("risk_library_label", ""),
                "risk_type": top.get("risk_type", ""),
                "evidence": top.get("evidence", ""),
                "reason": top.get("reason", ""),
                "ocr_text": img.get("ocr_text", ""),
                "ocr_text_zh": img.get("ocr_text_zh", ""),
                "ocr_engine": img.get("ocr_engine", ""),
                "asset_rel": self._to_job_rel(img.get("local_path"), job_root),
            })
        images_out.sort(key=lambda i: _severity_rank(i.get("severity")), reverse=True)
        return images_out

    def _build_evidence_index(
        self,
        subject: AuditSubject,
        image_analyses: list[dict],
        video_results: list[dict],
        comments: list[dict],
    ) -> dict:
        thresholds = self._active_thresholds()
        review_threshold = int(thresholds.get("review", 40))
        image_units: list[dict] = []
        video_units: list[dict] = []
        timeline_frames: list[dict] = []
        review_sheets: list[dict] = []
        segment_reviews: list[dict] = []
        ocr_chunks: list[dict] = []
        asr_chunks: list[dict] = []
        asr_segments: list[dict] = []
        ocr_items: list[dict] = []
        evidence_catalog: list[dict] = []

        if subject.title.strip():
            evidence_catalog.append({
                "evidence_id": "text:title",
                "source": "title",
                "primary_modality": "text",
                "text": self._truncate_text(subject.title, 240),
                "translation_zh": self._truncate_text(subject.title_zh, 240),
                "risk_score": 0,
                "evidence_risk_level": "none",
            })
        if subject.desc.strip():
            evidence_catalog.append({
                "evidence_id": "text:desc",
                "source": "desc",
                "primary_modality": "text",
                "text": self._truncate_text(subject.desc, 500),
                "translation_zh": self._truncate_text(subject.desc_zh, 500),
                "risk_score": 0,
                "evidence_risk_level": "none",
            })

        for image_index, image in enumerate(image_analyses, start=1):
            source = f"image:{image_index}"
            unit = {
                "audit_status": image.get("audit_status", "completed"),
                "evidence_id": image.get("evidence_id") or source,
                "index": image.get("index", image_index - 1),
                "source": source,
                "asset_rel": image.get("asset_rel") or self._to_job_rel(
                    image.get("local_path"),
                    settings.outputs_dir / self.job_id,
                ),
                "url": image.get("url", ""),
                "ocr_text": image.get("ocr_text", ""),
                "ocr_text_zh": image.get("ocr_text_zh", ""),
                "ocr_engine": image.get("ocr_engine", ""),
                "ocr_language": image.get("ocr_language", ""),
                "ocr_confidence": image.get("ocr_confidence", 0.0),
                "visual_summary": image.get("visual_summary", ""),
                "benign_context": image.get("benign_context", ""),
                "risk_items": self._compact_risk_items(
                    image.get("risk_items") or [],
                    application_stage="image_evidence",
                ),
                "error": image.get("error", ""),
            }
            image_units.append(unit)
            for risk_index, risk in enumerate(unit["risk_items"], start=1):
                if self._is_ruleset_v2():
                    risk_level = self._strict_v2_risk_level(
                        risk.get("severity"),
                        field="image_evidence.severity",
                        allow_none=False,
                    )
                    score = self._risk_score_for_level(risk_level)
                else:
                    score = self._normalize_risk_score(
                        risk.get("score"), risk.get("severity") or "low"
                    )
                    risk_level = self._level_from_score(score, thresholds)
                catalog_item = {
                    "evidence_id": f"{source}/risk:{risk_index}",
                    "source": source,
                    "primary_modality": "vision",
                    "asset_rel": unit["asset_rel"],
                    "visual_summary": unit["visual_summary"],
                    "risk_library_id": risk.get("risk_library_id", ""),
                    "risk_library_label": risk.get("risk_library_label", ""),
                    "risk_type": risk.get("risk_type", ""),
                    "reason": risk.get("reason") or risk.get("evidence", ""),
                    "risk_score": score,
                    "evidence_risk_level": risk_level,
                }
                if self._is_ruleset_v2():
                    catalog_item["rule_id"] = risk.get("rule_id", "")
                evidence_catalog.append(catalog_item)

        for video_offset, video in enumerate(video_results, start=1):
            video_ref = f"video:{int(video.get('index', video_offset - 1) or 0) + 1}"
            transcript = video.get("transcript") or {}
            frame_by_id: dict[str, dict] = {}
            compact_frames = []
            for frame in video.get("timeline_frames") or video.get("frames") or []:
                frame_id = str(frame.get("frame_id") or "")
                frame_ref = f"{video_ref}/frame:{frame_id}"
                item = {
                    "source": frame_ref,
                    "video_frame_source": f"video_frame:{round(float(frame.get('timestamp') or 0.0), 2)}",
                    "video_source": video_ref,
                    "frame_id": frame_id,
                    "timestamp": frame.get("timestamp"),
                    "frame_number": frame.get("frame_number"),
                    "asset_rel": frame.get("asset_rel") or self._to_job_rel(
                        frame.get("path"),
                        settings.outputs_dir / self.job_id,
                    ),
                    "ocr_text": frame.get("ocr_text", ""),
                    "ocr_text_zh": frame.get("ocr_text_zh", ""),
                    "ocr_engine": frame.get("ocr_engine", ""),
                    "ocr_language": frame.get("ocr_language", ""),
                    "ocr_confidence": frame.get("ocr_confidence", 0.0),
                }
                frame_by_id[frame_id] = item
                compact_frames.append(item)
                timeline_frames.append(item)
                if item["ocr_text"] or item["ocr_text_zh"]:
                    ocr_items.append({
                        "source": frame_ref,
                        "timestamp": item["timestamp"],
                        "text": item["ocr_text"],
                        "text_zh": item["ocr_text_zh"],
                        "language": item["ocr_language"],
                        "confidence": item["ocr_confidence"],
                        "engine": item["ocr_engine"],
                        "asset_rel": item["asset_rel"],
                        "frame_id": frame_id,
                    })

            for segment_number, seg in enumerate(transcript.get("segments") or [], start=1):
                text = self._truncate_text(seg.get("text", ""), 500)
                text_zh = self._truncate_text(seg.get("translation_zh", ""), 600)
                if not text and not text_zh:
                    continue
                asr_segments.append({
                    "source": f"{video_ref}/asr-raw:{segment_number}",
                    "audio_source": f"video_audio:{self._time_range(seg.get('start'), seg.get('end')).replace('s', '')}",
                    "start": seg.get("start"),
                    "end": seg.get("end"),
                    "text": text,
                    "source_text_dolphin": self._truncate_text(seg.get("source_text_dolphin") or text, 500),
                    "source_text_mms": self._truncate_text(seg.get("source_text_mms", ""), 500),
                    "translation_zh": text_zh,
                    "language": transcript.get("language", ""),
                    "confidence": seg.get("translation_confidence", ""),
                })

            video_review_sheets = video.get("review_sheets") or []
            for sheet in video_review_sheets:
                stored_sheet = {**sheet, "source": sheet.get("segment_id"), "video_source": video_ref}
                review_sheets.append(stored_sheet)
                for chunk in sheet.get("ocr_chunks") or []:
                    ocr_chunks.append({**chunk, "video_source": video_ref})
                for chunk in sheet.get("asr_chunks") or []:
                    asr_chunks.append({**chunk, "video_source": video_ref})

            video_segment_reviews = []
            for segment in video.get("segment_reviews") or []:
                analysis = segment.get("analysis") or {}
                compact_segment = {
                    "audit_status": analysis.get("audit_status", "completed"),
                    "source": segment.get("segment_id"),
                    "video_source": video_ref,
                    "segment_id": segment.get("segment_id"),
                    "index": segment.get("index"),
                    "asset_rel": segment.get("asset_rel"),
                    "start": segment.get("start"),
                    "end": segment.get("end"),
                    "frame_ids": segment.get("frame_ids") or [],
                    "segment_summary": analysis.get("segment_summary", ""),
                    "segment_score": analysis.get("segment_score", 0),
                    "segment_level": analysis.get("segment_level", "none"),
                    "visual_risks": analysis.get("visual_risks") or [],
                    "ocr_risks": analysis.get("ocr_risks") or [],
                    "asr_risks": analysis.get("asr_risks") or [],
                    "library_reviews": segment.get("library_reviews") or [],
                }
                if self._is_ruleset_v2():
                    compact_segment["matched_exemption_ids"] = (
                        analysis.get("matched_exemption_ids") or []
                    )
                segment_reviews.append(compact_segment)
                video_segment_reviews.append(compact_segment)

                for risk_index, risk in enumerate(compact_segment["visual_risks"], start=1):
                    frame_ids = risk.get("frame_ids") or []
                    frame = frame_by_id.get(str(frame_ids[0])) if frame_ids else {}
                    risk_library_id = str(risk.get("risk_library_id") or "").strip()
                    library_prefix = f"{risk_library_id}/" if risk_library_id else ""
                    evidence_catalog.append({
                        "evidence_id": f"{segment.get('segment_id')}/{library_prefix}visual-risk:{risk_index}",
                        "rule_id": risk.get("rule_id", ""),
                        "source": (frame or {}).get("source") or segment.get("segment_id"),
                        "primary_modality": "vision",
                        "frame_ids": frame_ids,
                        "frame_id": (frame or {}).get("frame_id", ""),
                        "frame_number": (frame or {}).get("frame_number"),
                        "timestamp": (frame or {}).get("timestamp"),
                        "asset_rel": (frame or {}).get("asset_rel", ""),
                        "risk_library_id": risk_library_id,
                        "risk_library_label": risk.get("risk_library_label", ""),
                        "risk_type": risk.get("risk_type", ""),
                        "reason": risk.get("reason", ""),
                        "risk_score": risk.get("score", 0),
                        "evidence_risk_level": risk.get("risk_level", "none"),
                    })
                ocr_by_id = {str(item.get("ocr_chunk_id") or ""): item for item in segment.get("ocr_chunks") or []}
                for risk_index, risk in enumerate(compact_segment["ocr_risks"], start=1):
                    chunk = ocr_by_id.get(str(risk.get("ocr_chunk_id") or "")) or {}
                    frame_ids = risk.get("frame_ids") or []
                    frame = frame_by_id.get(str(frame_ids[0])) if frame_ids else {}
                    risk_library_id = str(risk.get("risk_library_id") or "").strip()
                    library_prefix = f"{risk_library_id}/" if risk_library_id else ""
                    source_text = "\n".join(
                        item.get("source_text", "") for item in chunk.get("items") or [] if item.get("source_text")
                    )
                    translation_zh = "\n".join(
                        item.get("translation_zh", "") for item in chunk.get("items") or [] if item.get("translation_zh")
                    )
                    evidence_catalog.append({
                        "evidence_id": f"{segment.get('segment_id')}/{library_prefix}ocr-risk:{risk_index}",
                        "rule_id": risk.get("rule_id", ""),
                        "source": (frame or {}).get("source") or segment.get("segment_id"),
                        "primary_modality": "ocr",
                        "ocr_chunk_id": risk.get("ocr_chunk_id"),
                        "frame_ids": frame_ids,
                        "frame_id": (frame or {}).get("frame_id", ""),
                        "frame_number": (frame or {}).get("frame_number"),
                        "timestamp": (frame or {}).get("timestamp"),
                        "asset_rel": (frame or {}).get("asset_rel", ""),
                        "ocr_text": source_text,
                        "ocr_text_zh": translation_zh,
                        "ocr_context": chunk.get("items") or [],
                        "start": chunk.get("start"),
                        "end": chunk.get("end"),
                        "risk_library_id": risk_library_id,
                        "risk_library_label": risk.get("risk_library_label", ""),
                        "risk_type": risk.get("risk_type", ""),
                        "reason": risk.get("reason", ""),
                        "risk_score": risk.get("score", 0),
                        "evidence_risk_level": risk.get("risk_level", "none"),
                    })
                asr_by_id = {str(item.get("asr_chunk_id") or ""): item for item in segment.get("asr_chunks") or []}
                for risk_index, risk in enumerate(compact_segment["asr_risks"], start=1):
                    chunk = asr_by_id.get(str(risk.get("asr_chunk_id") or "")) or {}
                    risk_library_id = str(risk.get("risk_library_id") or "").strip()
                    library_prefix = f"{risk_library_id}/" if risk_library_id else ""
                    evidence_catalog.append({
                        "evidence_id": f"{segment.get('segment_id')}/{library_prefix}asr-risk:{risk_index}",
                        "rule_id": risk.get("rule_id", ""),
                        "source": f"video_audio:{self._time_range(chunk.get('start'), chunk.get('end')).replace('s', '')}",
                        "video_source": video_ref,
                        "primary_modality": "asr",
                        "asr_chunk_id": risk.get("asr_chunk_id"),
                        "start": chunk.get("start"),
                        "end": chunk.get("end"),
                        "source_text_dolphin": chunk.get("source_text_dolphin", ""),
                        "source_text_mms": chunk.get("source_text_mms", ""),
                        "translation_zh": chunk.get("translation_zh", ""),
                        "asr_consistency": chunk.get("consistency", ""),
                        "risk_library_id": risk_library_id,
                        "risk_library_label": risk.get("risk_library_label", ""),
                        "risk_type": risk.get("risk_type", ""),
                        "reason": risk.get("reason", ""),
                        "risk_score": risk.get("score", 0),
                        "evidence_risk_level": risk.get("risk_level", "none"),
                    })

            video_units.append({
                "source": video_ref,
                "asset_rel": self._to_job_rel(video.get("local_path"), settings.outputs_dir / self.job_id),
                "timeline_frame_count": len(compact_frames),
                "review_sheet_count": len(video_review_sheets),
                "segment_review_count": len(video_segment_reviews),
                "duration": video.get("duration", 0.0),
                "transcript_summary": self._truncate_text(transcript.get("text_zh") or transcript.get("text") or "", 420),
                "asr_raw_rel": transcript.get("asr_raw_rel"),
                "segment_reviews": video_segment_reviews,
            })

        comment_units = []
        for comment in comments:
            comment_id = str(comment.get("comment_id") or comment.get("id") or "")
            unit = {
                "source": f"comment:{comment_id}",
                "comment_id": comment_id,
                "nickname": comment.get("nickname", ""),
                "text": comment.get("source_text") or comment.get("content") or "",
                "translation_zh": comment.get("translation_zh", ""),
                "risk_score": comment.get("risk_score"),
                "risk_level": comment.get("risk_level", ""),
                "risk_library_id": comment.get("risk_library_id", ""),
                "risk_library_label": comment.get("risk_library_label", ""),
                "secondary_library_ids": comment.get("secondary_library_ids") or [],
                "risk_type": comment.get("risk_type", ""),
                "risk_basis": comment.get("risk_basis", ""),
                "exemption_basis": comment.get("exemption_basis", ""),
                "evidence_quote": comment.get("evidence_quote", ""),
                "audit_status": comment.get("audit_status", "failed"),
            }
            if self._is_ruleset_v2():
                unit["rule_id"] = comment.get("rule_id", "")
            comment_units.append(unit)
            if comment.get("media_contract_version"):
                evidence_catalog.extend(self._comment_evidence_items([comment]))
                continue
            if unit["audit_status"] == "completed" and (
                int(unit.get("risk_score") or 0) > 0
                if self._is_ruleset_v2()
                else int(unit.get("risk_score") or 0) >= review_threshold
            ):
                catalog_item = {
                    "evidence_id": f"comment:{comment_id}",
                    "source": f"comment:{comment_id}",
                    "primary_modality": "comment",
                    "comment_id": comment_id,
                    "nickname": unit["nickname"],
                    "text": unit["text"],
                    "translation_zh": unit["translation_zh"],
                    "risk_library_id": unit["risk_library_id"],
                    "risk_library_label": unit["risk_library_label"],
                    "secondary_library_ids": unit["secondary_library_ids"],
                    "risk_type": unit["risk_type"],
                    "reason": unit["risk_basis"],
                    "exemption_basis": unit["exemption_basis"],
                    "risk_score": unit["risk_score"],
                    "evidence_risk_level": unit["risk_level"],
                }
                if self._is_ruleset_v2():
                    catalog_item["rule_id"] = unit["rule_id"]
                evidence_catalog.append(catalog_item)

        return {
            "text_context": {
                "title": subject.title,
                "title_zh": subject.title_zh,
                "desc": subject.desc,
                "desc_zh": subject.desc_zh,
                "comments_count": len(comments),
            },
            "image_units": image_units,
            "video_units": video_units,
            "timeline_frames": timeline_frames,
            "review_sheets": review_sheets,
            "segment_reviews": segment_reviews,
            "ocr_chunks": ocr_chunks,
            "asr_chunks": asr_chunks,
            "asr_segments": asr_segments,
            "asr_raw": [
                {"source": video.get("source"), "asr_raw_rel": (video.get("transcript") or {}).get("asr_raw_rel")}
                for video in video_results
                if (video.get("transcript") or {}).get("asr_raw_rel")
            ],
            "ocr_items": ocr_items,
            "comment_units": comment_units,
            "evidence_catalog": evidence_catalog,
            "final_evidence_refs": [],
            "moment_sheets": [],
            "moments": [],
            "precise_sheets": [],
        }

    def _build_legacy_evidence_index(self, subject: AuditSubject, image_analyses: list[dict], video_results: list[dict]) -> dict:
        image_units = []
        for image in image_analyses:
            image_units.append({
                "evidence_id": image.get("evidence_id") or f"image:{image.get('index', len(image_units))}",
                "index": image.get("index"),
                "asset_rel": image.get("asset_rel") or self._to_job_rel(image.get("local_path"), settings.outputs_dir / self.job_id),
                "url": image.get("url", ""),
                "ocr_text": image.get("ocr_text", ""),
                "ocr_text_zh": image.get("ocr_text_zh", ""),
                "ocr_engine": image.get("ocr_engine", ""),
                "ocr_language": image.get("ocr_language", ""),
                "ocr_confidence": image.get("ocr_confidence", 0.0),
                "visual_summary": image.get("visual_summary", ""),
                "benign_context": image.get("benign_context", ""),
                "risk_items": self._compact_risk_items(
                    image.get("risk_items") or [],
                    application_stage="image_evidence",
                ),
                "error": image.get("error", ""),
            })

        video_units = []
        timeline_frames = []
        moment_sheets = []
        moments = []
        precise_sheets = []
        asr_segments = []
        ocr_items = []
        for video in video_results:
            video_ref = f"video:{int(video.get('index', len(video_units)) or 0) + 1}"
            transcript = video.get("transcript") or {}
            for seg in transcript.get("segments") or []:
                text = self._truncate_text(seg.get("text", ""), 220)
                text_zh = self._truncate_text(seg.get("translation_zh", ""), 260)
                if not text and not text_zh:
                    continue
                asr_segments.append({
                    "source": f"{video_ref}/audio",
                    "audio_source": f"video_audio:{self._time_range(seg.get('start'), seg.get('end')).replace('s', '')}",
                    "start": seg.get("start"),
                    "end": seg.get("end"),
                    "text": text,
                    "source_text_dolphin": self._truncate_text(seg.get("source_text_dolphin") or text, 220),
                    "source_text_mms": self._truncate_text(seg.get("source_text_mms", ""), 220),
                    "translation_zh": text_zh,
                    "language": transcript.get("language", ""),
                    "confidence": seg.get("translation_confidence", ""),
                    "engines": [
                        value
                        for value in [
                            transcript.get("asr_engine") or transcript.get("provider"),
                            "mms" if (transcript.get("mms") or {}).get("text") else "",
                            (transcript.get("translation") or {}).get("provider"),
                        ]
                        if value
                    ],
                })
            compact_frames = []
            for frame in video.get("timeline_frames") or video.get("frames") or []:
                frame_ref = f"{video_ref}/frame:{frame.get('frame_id')}"
                item = {
                    "source": frame_ref,
                    "video_frame_source": f"video_frame:{round(float(frame.get('timestamp') or 0.0), 2)}",
                    "frame_id": frame.get("frame_id"),
                    "timestamp": frame.get("timestamp"),
                    "frame_number": frame.get("frame_number"),
                    "asset_rel": frame.get("asset_rel") or self._to_job_rel(frame.get("path"), settings.outputs_dir / self.job_id),
                    "ocr_text": frame.get("ocr_text", ""),
                    "ocr_text_zh": frame.get("ocr_text_zh", ""),
                    "ocr_engine": frame.get("ocr_engine", ""),
                    "ocr_language": frame.get("ocr_language", ""),
                    "ocr_confidence": frame.get("ocr_confidence", 0.0),
                }
                compact_frames.append(item)
                timeline_frames.append(item)
                if item["ocr_text"] or item["ocr_text_zh"]:
                    ocr_items.append({
                        "source": frame_ref,
                        "timestamp": frame.get("timestamp"),
                        "text": item["ocr_text"],
                        "text_zh": item["ocr_text_zh"],
                        "language": item["ocr_language"],
                        "confidence": item["ocr_confidence"],
                        "engine": item["ocr_engine"],
                    })
            for sheet in video.get("moment_sheets") or []:
                moment_sheets.append({
                    "source": sheet.get("moment_id"),
                    "asset_rel": sheet.get("asset_rel"),
                    "start": sheet.get("start"),
                    "end": sheet.get("end"),
                    "frame_ids": sheet.get("frame_ids") or [],
                })
            for moment in video.get("moments") or []:
                analysis = moment.get("analysis") or {}
                moments.append({
                    "source": moment.get("moment_id"),
                    "asset_rel": moment.get("asset_rel"),
                    "start": moment.get("start"),
                    "end": moment.get("end"),
                    "frame_ids": moment.get("frame_ids") or [],
                    "summary": analysis.get("summary", ""),
                    "status": analysis.get("status", "safe"),
                    "candidate_frame_ids": analysis.get("candidate_frame_ids") or [],
                    "risk_types": analysis.get("risk_types") or [],
                    "reason": analysis.get("reason", ""),
                    "safe_context": analysis.get("safe_context", ""),
                })
            for precise in video.get("precise_sheets") or []:
                analysis = precise.get("analysis") or {}
                precise_sheets.append({
                    "source": precise.get("precise_sheet_id"),
                    "moment_id": precise.get("moment_id"),
                    "candidate_frame_id": precise.get("candidate_frame_id"),
                    "asset_rel": precise.get("asset_rel"),
                    "center_timestamp": precise.get("center_timestamp"),
                    "visual_summary": analysis.get("visual_summary", ""),
                    "safe_context": analysis.get("safe_context", ""),
                    "risk_items": analysis.get("risk_items") or [],
                })
            video_units.append({
                "source": video_ref,
                "asset_rel": self._to_job_rel(video.get("local_path"), settings.outputs_dir / self.job_id),
                "timeline_frame_count": len(video.get("timeline_frames") or video.get("frames") or []),
                "moment_count": len(video.get("moments") or []),
                "precise_sheet_count": len(video.get("precise_sheets") or []),
                "transcript_summary": self._truncate_text(transcript.get("text_zh") or transcript.get("text") or "", 420),
                "asr_raw_rel": transcript.get("asr_raw_rel"),
                "moments": [moment for moment in moments if str(moment.get("source", "")).startswith(video_ref)],
            })

        return {
            "text_context": {
                "title": subject.title,
                "desc": subject.desc,
                "comments_count": len(subject.comments),
            },
            "image_units": image_units,
            "video_units": video_units,
            "timeline_frames": timeline_frames,
            "moment_sheets": moment_sheets,
            "moments": moments,
            "precise_sheets": precise_sheets,
            "asr_segments": asr_segments,
            "asr_raw": [
                {"source": video.get("source"), "asr_raw_rel": (video.get("transcript") or {}).get("asr_raw_rel")}
                for video in video_results
                if (video.get("transcript") or {}).get("asr_raw_rel")
            ],
            "ocr_items": ocr_items,
            "final_evidence_refs": [],
        }

    def _write_evidence_index(self, note_id: str, evidence_index: dict) -> Path:
        target = settings.outputs_dir / self.job_id / "assets" / note_id / "evidence_index.json"
        self._write_execution_json(target, evidence_index)
        return target

    def _format_evidence_index_for_prompt(self, evidence_index: dict) -> str:
        compact = {
            "video_text_context": {
                "ocr_global_text": self._global_ocr_text_for_prompt(evidence_index),
                "asr_global_text": self._global_asr_text_for_prompt(evidence_index),
            },
            "video_visual_context": self._video_visual_context_for_prompt(evidence_index),
            "candidate_context": self._candidate_context_for_prompt(evidence_index),
        }
        text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        limit = settings.fusion_frame_evidence_max_chars
        if limit > 0 and len(text) > limit:
            compact["candidate_context"] = compact["candidate_context"][: max(1, VIDEO_CANDIDATE_CONTEXT_MAX_ITEMS // 2)]
            text_context = compact["video_text_context"]
            text_context["ocr_global_text"] = self._truncate_text(
                text_context.get("ocr_global_text", ""),
                max(400, VIDEO_TEXT_CONTEXT_MAX_CHARS // 2),
            )
            text_context["asr_global_text"] = self._truncate_text(
                text_context.get("asr_global_text", ""),
                max(400, VIDEO_TEXT_CONTEXT_MAX_CHARS // 2),
            )
            compact["video_visual_context"] = self._truncate_text(
                compact.get("video_visual_context", ""),
                max(300, VIDEO_VISUAL_CONTEXT_MAX_CHARS // 2),
            )
            text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        return text

    def _global_ocr_text_for_prompt(self, evidence_index: dict) -> str:
        texts = []
        for item in evidence_index.get("ocr_items") or []:
            text = self._preferred_text(item)
            if text:
                texts.append(text)
        return self._compact_text_sequence(texts, VIDEO_TEXT_CONTEXT_MAX_CHARS)

    def _global_asr_text_for_prompt(self, evidence_index: dict) -> str:
        texts = []
        for item in evidence_index.get("asr_segments") or []:
            text = self._preferred_text(item)
            if text:
                texts.append(text)
        return self._compact_text_sequence(texts, VIDEO_TEXT_CONTEXT_MAX_CHARS)

    def _video_visual_context_for_prompt(self, evidence_index: dict) -> str:
        summaries = []
        moments = sorted(
            evidence_index.get("moments") or [],
            key=lambda item: float(item.get("start") or 0.0),
        )
        for moment in moments:
            summary = (
                str(moment.get("summary") or "").strip()
                or str(moment.get("reason") or "").strip()
                or str(moment.get("safe_context") or "").strip()
            )
            if not summary:
                continue
            source = str(moment.get("source") or "").strip()
            prefix = f"{source}：" if source else ""
            summaries.append(prefix + summary)
        return self._compact_text_sequence(summaries, VIDEO_VISUAL_CONTEXT_MAX_CHARS, separator="；")

    def _candidate_context_for_prompt(self, evidence_index: dict) -> list[dict]:
        out: list[dict] = []
        moments_by_source = {
            str(moment.get("source") or ""): moment
            for moment in evidence_index.get("moments") or []
            if moment.get("source")
        }
        covered_moments: set[str] = set()
        for precise in evidence_index.get("precise_sheets") or []:
            if len(out) >= VIDEO_CANDIDATE_CONTEXT_MAX_ITEMS:
                break
            candidate_frame_id = str(precise.get("candidate_frame_id") or "").strip()
            moment_id = str(precise.get("moment_id") or "").strip()
            moment = moments_by_source.get(moment_id) or {}
            center_source = self._frame_source_for_candidate(
                evidence_index,
                candidate_frame_id,
                precise.get("center_timestamp"),
            )
            out.append({
                "candidate_id": str(precise.get("source") or f"{moment_id}:{candidate_frame_id}" or len(out) + 1),
                "moment": moment_id,
                "center_source": center_source,
                "visual": {
                    "summary": self._truncate_text(precise.get("visual_summary", ""), 140),
                    "safe": self._truncate_text(precise.get("safe_context", ""), 120),
                    "risks": self._compact_precise_risks(precise.get("risk_items") or [], center_source),
                },
                "ocr": self._candidate_ocr_for_prompt(evidence_index, [candidate_frame_id]),
                "asr": self._candidate_asr_for_prompt(evidence_index, moment),
            })
            if moment_id:
                covered_moments.add(moment_id)

        for moment in evidence_index.get("moments") or []:
            if len(out) >= VIDEO_CANDIDATE_CONTEXT_MAX_ITEMS:
                break
            moment_id = str(moment.get("source") or "").strip()
            if moment_id in covered_moments or moment.get("status") != "suspicious":
                continue
            frame_ids = [str(value) for value in (moment.get("candidate_frame_ids") or []) if str(value).strip()]
            center_source = self._frame_source_for_candidate(evidence_index, frame_ids[0] if frame_ids else "", None)
            out.append({
                "candidate_id": f"{moment_id}:coarse" if moment_id else f"coarse:{len(out) + 1}",
                "moment": moment_id,
                "center_source": center_source,
                "visual": {
                    "summary": self._truncate_text(moment.get("reason", ""), 140),
                    "safe": "",
                    "risks": [],
                },
                "ocr": self._candidate_ocr_for_prompt(evidence_index, frame_ids),
                "asr": self._candidate_asr_for_prompt(evidence_index, moment),
            })
        return out

    def _compact_precise_risks(self, risk_items: list[dict], fallback_source: str) -> list[dict]:
        out = []
        for item in risk_items[:VIDEO_CANDIDATE_TEXT_MAX_ITEMS]:
            if not isinstance(item, dict):
                continue
            timestamp = item.get("timestamp")
            source = fallback_source
            try:
                source = f"video_frame:{float(timestamp):.2f}"
            except (TypeError, ValueError):
                pass
            out.append({
                "source": source,
                "level": str(item.get("severity") or "low"),
                "type": self._truncate_text(item.get("risk_type", ""), 60),
                "text": self._truncate_text(item.get("evidence", ""), 100),
                "reason": self._truncate_text(item.get("reason", ""), 100),
            })
        return out

    def _candidate_ocr_for_prompt(self, evidence_index: dict, frame_ids: list[str]) -> list[dict]:
        targets = {str(frame_id) for frame_id in frame_ids if str(frame_id).strip()}
        if not targets:
            return []
        frame_sources = self._frame_sources_by_id(evidence_index)
        out = []
        for item in evidence_index.get("ocr_items") or []:
            source = str(item.get("source") or "")
            frame_id = source.rsplit(":", 1)[-1] if ":" in source else ""
            if frame_id not in targets:
                continue
            text = self._preferred_text(item)
            if not text:
                continue
            out.append({
                "source": frame_sources.get(frame_id) or self._source_from_timestamp(item.get("timestamp")),
                "text": self._truncate_text(text, settings.fusion_ocr_text_max_chars),
            })
            if len(out) >= VIDEO_CANDIDATE_TEXT_MAX_ITEMS:
                break
        return out

    def _candidate_asr_for_prompt(self, evidence_index: dict, moment: dict) -> list[dict]:
        if not moment:
            return []
        try:
            range_start = float(moment.get("start") or 0.0)
            range_end = float(moment.get("end") if moment.get("end") is not None else range_start)
        except (TypeError, ValueError):
            return []
        out = []
        for seg in evidence_index.get("asr_segments") or []:
            try:
                start = float(seg.get("start") or 0.0)
                end = float(seg.get("end") if seg.get("end") is not None else start)
            except (TypeError, ValueError):
                continue
            if end < range_start or start > range_end:
                continue
            text = self._preferred_text(seg)
            if not text:
                continue
            out.append({
                "source": str(seg.get("audio_source") or f"video_audio:{start:.1f}-{end:.1f}"),
                "text": self._truncate_text(text, 220),
            })
            if len(out) >= VIDEO_CANDIDATE_TEXT_MAX_ITEMS:
                break
        return out

    def _frame_source_for_candidate(self, evidence_index: dict, frame_id: str, fallback_timestamp) -> str:
        frame_sources = self._frame_sources_by_id(evidence_index)
        if frame_id and frame_sources.get(frame_id):
            return frame_sources[frame_id]
        return self._source_from_timestamp(fallback_timestamp)

    @staticmethod
    def _frame_sources_by_id(evidence_index: dict) -> dict[str, str]:
        values = {}
        for frame in evidence_index.get("timeline_frames") or []:
            frame_id = str(frame.get("frame_id") or "").strip()
            source = str(frame.get("video_frame_source") or "").strip()
            if frame_id and source:
                values[frame_id] = source
        return values

    @staticmethod
    def _source_from_timestamp(timestamp) -> str:
        try:
            return f"video_frame:{float(timestamp):.2f}"
        except (TypeError, ValueError):
            return ""

    @staticmethod
    def _preferred_text(item: dict) -> str:
        return str(
            item.get("translation_zh")
            or item.get("text_zh")
            or item.get("text")
            or ""
        ).strip()

    def _compact_text_sequence(self, values: list[str], max_chars: int, separator: str = " | ") -> str:
        clean = []
        last = ""
        for value in values:
            text = " ".join(str(value or "").split())
            if not text or text == last:
                continue
            clean.append(text)
            last = text
        if not clean:
            return ""
        combined = separator.join(clean)
        if max_chars <= 0 or len(combined) <= max_chars:
            return combined
        marker = " … "
        half = max(1, (max_chars - len(marker)) // 2)
        head = separator.join(clean[: max(1, len(clean) // 2)])
        tail = separator.join(clean[max(1, len(clean) // 2):])
        head = head[:half].rstrip(separator)
        tail = tail[-half:].lstrip(separator)
        return f"{head}{marker}{tail}"

    def _relevant_asr_segments_for_index(self, evidence_index: dict) -> list[dict]:
        ranges = [
            (float(moment.get("start") or 0.0), float(moment.get("end") or 0.0), moment.get("source"))
            for moment in evidence_index.get("moments", [])
            if moment.get("status") == "suspicious"
        ]
        if not ranges:
            return []
        out = []
        for seg in evidence_index.get("asr_segments", []):
            try:
                start = float(seg.get("start") or 0.0)
                end = float(seg.get("end") if seg.get("end") is not None else start)
            except (TypeError, ValueError):
                continue
            for range_start, range_end, source in ranges:
                if end >= range_start and start <= range_end:
                    out.append({**seg, "moment_source": source})
                    break
        return out

    def _relevant_ocr_items_for_index(self, evidence_index: dict) -> list[dict]:
        candidate_frame_ids = {
            str(frame_id)
            for moment in evidence_index.get("moments", [])
            if moment.get("status") == "suspicious"
            for frame_id in moment.get("candidate_frame_ids", [])
        }
        if not candidate_frame_ids:
            return []
        out = []
        for item in evidence_index.get("ocr_items", []):
            source = str(item.get("source") or "")
            if any(source.endswith(f"/frame:{frame_id}") for frame_id in candidate_frame_ids):
                out.append(item)
        return out

    def _format_relevant_transcripts_for_prompt(self, video_results: list[dict]) -> str:
        lines: list[str] = []
        for video in video_results:
            transcript = video.get("transcript") or {}
            summary = self._truncate_text(transcript.get("text_zh") or transcript.get("text") or "", 520)
            if summary:
                lines.append(f"[ASR全局摘要] {summary}")
            ranges = [
                (float(moment.get("start") or 0.0), float(moment.get("end") or 0.0))
                for moment in video.get("moments", []) or []
                if (moment.get("analysis") or {}).get("status") == "suspicious"
            ]
            if not ranges:
                continue
            for seg in transcript.get("segments") or []:
                try:
                    start = float(seg.get("start") or 0.0)
                    end = float(seg.get("end") if seg.get("end") is not None else start)
                except (TypeError, ValueError):
                    continue
                if not any(end >= range_start and start <= range_end for range_start, range_end in ranges):
                    continue
                text = self._truncate_text(seg.get("text", ""), 220)
                text_zh = self._truncate_text(seg.get("translation_zh", ""), 260)
                if text_zh and text:
                    lines.append(f"[ASR相关片段 {start:.1f}-{end:.1f}] {text_zh} / 原文:{text}")
                elif text_zh or text:
                    lines.append(f"[ASR相关片段 {start:.1f}-{end:.1f}] {text_zh or text}")
        return "\n".join(lines).strip() or "（无相关语音转写内容）"

    def _format_comments_for_prompt(self, comments: list[dict]) -> str:
        limit = max(0, settings.fusion_max_comments)
        compact: list[dict] = []
        for comment in comments[:limit]:
            text = self._truncate_text(comment.get("content", ""), settings.fusion_comment_max_chars)
            if not text:
                continue
            comment_id = comment.get("comment_id") or comment.get("id") or ""
            compact.append({
                "comment_id": str(comment_id or ""),
                "nickname": str(comment.get("nickname") or ""),
                "text": text,
            })
        if not compact:
            return "（无评论）"
        payload = {
            "comments": compact,
            "comment_count": len(comments),
            "included_count": len(compact),
        }
        if len(comments) > limit:
            payload["truncated"] = True
            payload["limit"] = limit
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def _media_summary_for_comment_audit(self, image_analyses: list[dict], video_results: list[dict]) -> str:
        values: list[str] = []
        for image in image_analyses:
            summary = self._truncate_text(image.get("visual_summary", ""), 100)
            risks = [
                self._truncate_text(item.get("risk_type") or item.get("reason", ""), 40)
                for item in image.get("risk_items") or []
                if isinstance(item, dict)
            ]
            if summary or risks:
                values.append(f"图片：{summary}" + (f"；风险线索：{'、'.join(risks[:3])}" if risks else ""))
        for video in video_results:
            for segment in video.get("segment_reviews") or []:
                analysis = segment.get("analysis") or {}
                summary = self._truncate_text(analysis.get("segment_summary", ""), 100)
                score = self._normalize_risk_score(analysis.get("segment_score"), "none")
                if summary:
                    values.append(f"视频{segment.get('index', '')}段：{summary}（{score}分）")
        return self._truncate_text("\n".join(values) or "未提取到明确媒体摘要", 1200)

    def _audit_comments(self, subject: AuditSubject, media_summary: str) -> list[dict]:
        if not subject.comments:
            return []
        job_store.log(self.job_id, f"笔记 {subject.note_id}：开始逐条评论审核，共 {len(subject.comments)} 条")

        def prepare(index_and_comment: tuple[int, dict]) -> dict:
            index, raw = index_and_comment
            comment = dict(raw)
            comment_id = str(comment.get("comment_id") or comment.get("id") or f"{subject.note_id}:comment:{index + 1}")
            source_text = str(comment.get("content") or comment.get("text") or "").strip()
            comment["comment_id"] = comment_id
            comment["content"] = source_text
            comment["source_text"] = source_text
            existing_translation = str(comment.get("translation_zh") or "").strip()
            if existing_translation:
                comment["translation_zh"] = existing_translation
                comment["translation_status"] = "completed"
                comment["translation_required"] = False
                return comment
            language = str(comment.get("language") or comment.get("lang") or "")
            translation_required = self.translator.should_translate(source_text, language)
            comment["translation_required"] = translation_required
            comment["translation_zh"] = ""
            comment["translation_status"] = "pending" if translation_required else "not_needed"
            return comment

        prepared = [prepare(item) for item in enumerate(subject.comments)]
        translation_required_count = sum(bool(item.get("translation_required")) for item in prepared)
        if translation_required_count:
            job_store.log(
                self.job_id,
                f"笔记 {subject.note_id}：评论审核将由同一次模型调用完成中文翻译，"
                f"需翻译={translation_required_count}",
            )

        # Do not clear an earlier media/provider failure when isolating comments.
        self._assert_authoritative_provider_healthy()
        audited_by_id: dict[str, dict] = {}
        media_profile = getattr(self, "prompt_profile_snapshot", {}) or {}
        media_manifest = getattr(subject, "comment_media_manifest", None)
        media_enabled = bool(subject.platform == "dy" and media_profile.get("comment_media_config") and media_manifest is not None)
        media_comment_ids = {r.get("comment_id") for r in (media_manifest or {}).get("resources", [])}
        text_paths = {}
        comments_for_model = []
        for comment in prepared:
            comment_id = str(comment.get("comment_id") or "")
            if media_enabled and comment_id in media_comment_ids:
                from .comment_media_execution import text_receipt_path, read_text_receipt
                path = text_receipt_path(settings.outputs_dir / self.job_id, subject, comment, media_summary, media_profile, self._text_inference_options("comment_audit"))
                text_paths[comment_id] = path
                saved_text = read_text_receipt(path)
                if saved_text:
                    audited_by_id[comment_id] = saved_text
                    continue
            if str(comment.get("source_text") or "").strip():
                comments_for_model.append(comment)
                continue
            audited_by_id[comment_id] = self._empty_comment_audit_result()

        empty_count = sum(not str(c.get("source_text") or "").strip() for c in prepared)
        if empty_count:
            job_store.log(
                self.job_id,
                f"笔记 {subject.note_id}：{empty_count} 条无正文评论已完成文字部分处理，不调用文字模型；含附件的继续媒体审核",
            )

        batch_size = max(1, settings.comment_audit_batch_size)
        if self._is_ruleset_v2():
            batches, oversized = self._pack_v2_comment_audit_batches(
                subject,
                media_summary,
                comments_for_model,
                max_batch_size=min(20, batch_size),
            )
            audited_by_id.update(oversized)
        else:
            batches = [
                comments_for_model[offset : offset + batch_size]
                for offset in range(0, len(comments_for_model), batch_size)
            ]

        def audit_batch(index_and_batch: tuple[int, list[dict]]) -> dict[str, dict]:
            batch_index, batch = index_and_batch
            result = self._audit_comment_batch_with_fallback(
                subject,
                media_summary,
                batch,
                batch_label=f"{batch_index}/{len(batches)}",
            )
            # Persist each batch before another batch or fusion can fail. These
            # receipts are evidence, not an automatic cross-configuration cache.
            folder = settings.outputs_dir / self.job_id / "comment_audit_batches"
            path = folder / f"{subject.note_id}-{batch_index}-{time_ns()}.json"
            payload = {"note_id": subject.note_id, "batch": batch_index,
                       "results": result}
            with audit_storage_write():
                folder.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as handle:
                    path.chmod(0o600)
                    json.dump(payload, handle, ensure_ascii=False)
            return result

        batch_workers = max(1, min(4, settings.comment_audit_concurrency, len(batches)))
        indexed_batches = list(enumerate(batches, start=1))
        if batch_workers <= 1:
            batch_results = [audit_batch(item) for item in indexed_batches]
        else:
            with ThreadPoolExecutor(max_workers=batch_workers) as executor:
                batch_results = list(executor.map(audit_batch, indexed_batches))
        for result in batch_results:
            audited_by_id.update(result)
        # All futures have joined. Only explicitly isolated failures reach this
        # boundary; authentication/configuration errors still propagate.
        self._begin_subject_audit()

        prepared_ids = {str(c.get("comment_id") or "") for c in prepared}
        media_total = sum(1 for resource in (media_manifest or {}).get("resources", [])
                          if resource.get("comment_id") in prepared_ids) if media_enabled else 0
        media_progress = {"started": 0, "completed": 0, "failed": 0}
        def report_media_progress(event, resource, details):
            identity = f"评论 {resource['comment_id']}，附件 {resource['resource_id'][:12]}"
            if event == "started":
                media_progress["started"] += 1
                message = f"开始审核评论附件 {media_progress['started']}/{media_total}（{identity}）"
                level = "info"
            elif event == "request":
                message = (f"评论附件 {media_progress['started']}/{media_total}（{identity}）："
                           f"视觉模型调用 {details['attempt']}/{details['maximum']}")
                level = "info"
            else:
                result = details["result"]
                completed = result.get("audit_status") == "completed"
                media_progress["completed" if completed else "failed"] += 1
                reason = str(result.get("reason") or "media_incomplete").split(":", 1)[0]
                labels = {"decode_failed": "图片解码失败", "invalid_response": "模型输出校验失败",
                          "deadline": "审核时间预算用尽", "retry_exhausted": "临时请求失败且重试用尽",
                          "content_blocked": "供应商内容检查拦截", "configuration_gap": "审核配置不匹配"}
                outcome = "完成" if completed else f"未完成（{labels.get(reason, '附件未能完成审核')}）"
                message = (f"评论附件 {media_progress['started']}/{media_total}（{identity}）{outcome}，"
                           f"耗时={details['elapsed']:.1f}s；成功={media_progress['completed']}，"
                           f"失败={media_progress['failed']}")
                level = "info" if completed else "warning"
            job_store.log(self.job_id, f"笔记 {subject.note_id}：{message}", stage="media", level=level)
        if media_total:
            job_store.log(self.job_id, f"笔记 {subject.note_id}：文字批审结束，开始评论附件审核，共 {media_total} 个；附件完成后进入综合研判",
                          stage="media", level="info")
        output = []
        for comment in prepared:
            comment_id = str(comment.get("comment_id") or "")
            audit = audited_by_id.get(comment_id) or {
                "audit_status": "failed",
                "audit_error": "comment result missing after retries",
            }
            if media_enabled and comment_id in media_comment_ids:
                from .comment_media_execution import save_text_receipt, execute_comment_media
                if audit.get("audit_status") == "completed":
                    save_text_receipt(text_paths[comment_id], audit, self._assert_geographic_lease,
                                      getattr(self, "_execution_health", None))
                merged = execute_comment_media(comment, audit, subject=subject,
                    root=settings.outputs_dir / self.job_id, profile=media_profile,
                    media_summary=media_summary, check_active=self._assert_geographic_lease,
                    health=getattr(self, "_execution_health", None), on_progress=report_media_progress)
            else:
                merged = {**comment, **audit}
            merged.pop("translation_required", None)
            output.append(merged)
        output.sort(
            key=lambda item: (
                item.get("audit_status") == "completed",
                int(item.get("risk_score") or -1),
            ),
            reverse=True,
        )
        if media_enabled:
            failures = {}
            for comment in output:
                for media in comment.get("media_audits", []):
                    if media.get("audit_status") != "completed":
                        reason = str(media.get("reason") or "media_incomplete").split(":", 1)[0][:60]
                        failures[reason] = failures.get(reason, 0) + 1
            if failures:
                if not hasattr(self, "_audit_gaps"):
                    self._audit_gaps = []
                self._audit_gaps.append({"stage": "comment_media", "reason": "评论媒体未完整审核",
                    "status": "unreviewed", "error_code": "comment_media_incomplete",
                    "manual_review_required": True,
                    "failed_resources": sum(failures.values()), "reason_counts": dict(sorted(failures.items()))})
        stats = self._comment_audit_stats(output)
        job_store.log(
            self.job_id,
            f"笔记 {subject.note_id}：逐条评论审核完成，成功={stats['completed']}，失败={stats['failed']}，"
            f"达到复核阈值={stats['review_count']}，需翻译={stats['translation_required']}，"
            f"翻译成功={stats['translation_completed']}，翻译失败={stats['translation_failed']}",
            level="info" if stats["failed"] == 0 else "warning",
            reason="" if stats["failed"] == 0 else "部分评论审核或翻译未完成",
            error_code="" if stats["failed"] == 0 else "comment_audit_partial",
            retryable=False if stats["failed"] else None,
            action="exclude_failed_comments" if stats["failed"] else "",
        )
        return output

    def _pack_v2_comment_audit_batches(
        self,
        subject: AuditSubject,
        media_summary: str,
        comments: list[dict],
        *,
        max_batch_size: int,
    ) -> tuple[list[list[dict]], dict[str, dict]]:
        batches: list[list[dict]] = []
        oversized: dict[str, dict] = {}
        current: list[dict] = []
        batch_limit = max(1, min(20, max_batch_size))

        for comment in comments:
            if len(current) >= batch_limit:
                batches.append(current)
                current = []

            candidate = [*current, comment]
            try:
                self._render_comment_audit_prompt(subject, media_summary, candidate)
            except FusionAuditContractError as exc:
                if current:
                    batches.append(current)
                    current = []
                    try:
                        self._render_comment_audit_prompt(
                            subject,
                            media_summary,
                            [comment],
                        )
                    except FusionAuditContractError as single_exc:
                        oversized.update(
                            self._oversized_comment_audit_result(comment, single_exc)
                        )
                    else:
                        current = [comment]
                else:
                    oversized.update(
                        self._oversized_comment_audit_result(comment, exc)
                    )
            else:
                current = candidate

        if current:
            batches.append(current)
        return batches, oversized

    def _oversized_comment_audit_result(
        self,
        comment: dict,
        error: Exception,
    ) -> dict[str, dict]:
        comment_id = str(comment.get("comment_id") or "")
        result = {
            "audit_status": "failed",
            "audit_error": self._truncate_text(
                f"single comment cannot fit V2 prompt budget: {error}",
                180,
            ),
        }
        if comment.get("translation_required") and not comment.get("translation_zh"):
            result.update({
                "translation_status": "failed",
                "translation_error": "comment was not sent because its prompt exceeded the budget",
            })
        job_store.log(
            self.job_id,
            f"评论 {comment_id} 在保留 source_text/translation_zh 各最多300字后仍超过 "
            "V2 Prompt 总预算，已仅标记该条审核失败",
            level="error",
            reason="单条评论超过审核提示词预算",
            error_code="comment_prompt_budget_exceeded",
            retryable=False,
            action="exclude_comment",
        )
        return {comment_id: result}

    def _audit_comment_batch_with_fallback(
        self,
        subject: AuditSubject,
        media_summary: str,
        comments: list[dict],
        *,
        batch_label: str = "1/1",
    ) -> dict[str, dict]:
        if not comments:
            return {}
        normalized: dict[str, dict] = {}
        pending = list(comments)
        error = "model omitted comment result"
        errors_by_id: dict[str, str] = {}

        for attempt in (1, 2):
            round_requested = list(pending)
            request_batches = (
                [round_requested]
                if attempt == 1
                else [round_requested[offset : offset + 10] for offset in range(0, len(round_requested), 10)]
            )
            if attempt == 2 and len(request_batches) > 1:
                job_store.log(
                    self.job_id,
                    f"笔记 {subject.note_id}：评论审核批次 {batch_label} 补偿轮次拆分为"
                    f"{len(request_batches)} 个子批次，每批最多10条",
                )
            round_completed: dict[str, dict] = {}
            for sub_batch_index, requested in enumerate(request_batches, start=1):
                started_at = perf_counter()
                response_diagnostic = ""
                raw = {}
                sub_batch_label = (
                    f"，子批次={sub_batch_index}/{len(request_batches)}"
                    if len(request_batches) > 1
                    else ""
                )
                inference_options = self._text_inference_options("comment_audit")
                job_store.log(
                    self.job_id,
                    f"笔记 {subject.note_id}：评论审核批次 {batch_label} 模型调用 {attempt}/2"
                    f"{sub_batch_label} 开始，thinking={'on' if inference_options['enable_thinking'] else 'off'}，评论={len(requested)}",
                )
                try:
                    prompt = self._render_comment_audit_prompt(subject, media_summary, requested)
                    raw = self.qwen.audit_text(
                        prompt,
                        **inference_options,
                    )
                    raw_response = str(raw.get("raw_response") or "")
                    llm_meta = raw.get("_llm_meta") if isinstance(raw.get("_llm_meta"), dict) else {}
                    if llm_meta:
                        response_diagnostic = (
                            f"，finish_reason={llm_meta.get('finish_reason', 'unknown')}"
                            f"，input_tokens={llm_meta.get('prompt_tokens', 'unknown')}"
                            f"，output_tokens={llm_meta.get('completion_tokens', 'unknown')}"
                        )
                    if raw_response:
                        current = {}
                        error = (
                            "comment audit returned incomplete or invalid JSON "
                            f"(response_chars={len(raw_response)}, "
                            f"finish_reason={llm_meta.get('finish_reason', 'unknown')}, "
                            f"completion_tokens={llm_meta.get('completion_tokens', 'unknown')})"
                        )
                        response_diagnostic += f"，JSON解析失败，响应字符={len(raw_response)}"
                    else:
                        decoded = self._decode_comment_ids(raw, requested)
                        if self._is_ruleset_v2():
                            decoded = self._decode_comment_rule_codes(
                                decoded,
                                self._comment_rule_code_mapping(),
                            )
                        current = self._normalize_comment_audit_results(decoded, requested)
                        error = "model omitted comment result"
                except QwenTimeoutError as exc:
                    # The client already used the one allowed timeout retry.
                    # Do not turn this into another split-batch compensation round.
                    job_store.log(
                        self.job_id,
                        "评论审核请求连续两次超时，停止重试",
                        level="error",
                        reason="评论审核请求超时且重试已耗尽",
                        error_code="comment_audit_timeout",
                        retryable=False,
                        action="mark_batch_unreviewed",
                    )
                    normalized.update(self._unreviewed_comment_batch(
                        requested, "comment_audit_timeout"))
                    round_completed.update({str(c["comment_id"]): normalized[str(c["comment_id"])] for c in requested})
                    continue
                except QwenProviderError as exc:
                    code = self._isolatable_comment_provider_error(exc)
                    if not code:
                        raise AuditProviderCallError("comment Provider request failed") from exc
                    normalized.update(self._unreviewed_comment_batch(requested, code))
                    round_completed.update({str(c["comment_id"]): normalized[str(c["comment_id"])] for c in requested})
                    job_store.log(
                        self.job_id,
                        f"笔记 {subject.note_id}：评论批次 {batch_label} 未完成，"
                        f"{len(requested)} 条转人工复核，其余批次继续",
                        level="warning", error_code=code, retryable=False,
                        action="mark_batch_unreviewed",
                    )
                    continue
                except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                    raise
                except Exception as exc:
                    current = {}
                    error = str(exc)

                normalized.update(current)
                round_completed.update(current)
                for comment in requested:
                    comment_id = str(comment.get("comment_id") or "")
                    if comment_id not in current:
                        errors_by_id[comment_id] = error
                missing_count = sum(
                    str(comment.get("comment_id") or "") not in current
                    for comment in requested
                )
                if missing_count:
                    self._write_comment_id_failure(subject, requested, raw, attempt, batch_label)
                elapsed = perf_counter() - started_at
                job_store.log(
                    self.job_id,
                    f"笔记 {subject.note_id}：评论审核批次 {batch_label} 模型调用 {attempt}/2"
                    f"{sub_batch_label} 完成，返回有效={len(current)}，漏项={missing_count}，"
                    f"耗时={elapsed:.1f}s{response_diagnostic}",
                )

            pending = [
                comment
                for comment in round_requested
                if str(comment.get("comment_id") or "") not in round_completed
            ]
            if not pending:
                break
            if attempt == 1:
                job_store.log(
                    self.job_id,
                    f"笔记 {subject.note_id}：评论审核批次 {batch_label} 首次结果漏项={len(pending)}，"
                    "仅补偿重试一次",
                    level="warning",
                    reason="模型首次结果缺少部分评论",
                    error_code="comment_audit_incomplete",
                    retryable=True,
                    action="retry_missing_comments",
                )

        for comment in pending:
            comment_id = str(comment.get("comment_id") or "")
            normalized[comment_id] = {
                "audit_status": "failed",
                "audit_error": self._truncate_text(
                    f"{errors_by_id.get(comment_id, error)} after one retry",
                    180,
                ),
            }
            if comment.get("translation_required") and not comment.get("translation_zh"):
                normalized[comment_id].update({
                    "translation_status": "failed",
                    "translation_error": "comment translation missing after one retry",
                })
        if pending:
            job_store.log(
                self.job_id,
                f"笔记 {subject.note_id}：评论审核批次 {batch_label} 补偿重试后仍漏项={len(pending)}，"
                "已标记审核失败，不再继续重试",
                level="error",
                reason="补偿重试后仍缺少评论审核结果",
                error_code="comment_audit_retry_exhausted",
                retryable=False,
                action="mark_missing_comments_failed",
            )
        return normalized

    @staticmethod
    def _isolatable_comment_provider_error(exc: Exception) -> str:
        if is_content_blocked(exc):
            return "audit_content_blocked"
        seen = set()
        while exc is not None and id(exc) not in seen:
            seen.add(id(exc))
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                response = exc.response
                if response.status_code in {429, 500, 502, 503, 504}:
                    return "comment_provider_transient_exhausted"
            exc = exc.__cause__ or exc.__context__
        return ""

    @staticmethod
    def _unreviewed_comment_batch(comments: list[dict], code: str) -> dict[str, dict]:
        result = {}
        for comment in comments:
            item = {"audit_status": "failed", "audit_error": code,
                    "manual_review_required": True}
            if comment.get("translation_required") and not comment.get("translation_zh"):
                item.update(translation_status="failed", translation_error=code)
            result[str(comment["comment_id"])] = item
        return result

    @staticmethod
    def _comment_id_instructions() -> str:
        return ("\n单条无法审核时，输出该条 id、audit_status=unreviewed，省略评分及风险字段；"
                "其余评论继续独立审核，不得将无法审核写成零分或无风险。\n"
                "评论编号约束：输入 comment_id 是本次请求内短编号 C01、C02 等。"
                "输出 id 只能逐字选择本次给定编号，每个编号恰好一次；不得输出平台长 ID、"
                "猜测编号或按输出顺序省略编号。补试请求的编号以该次输入为准。\n")

    def _comment_rule_code_mapping(self) -> dict[str, str]:
        """Bind short model-facing codes to this request's frozen comment rules."""
        routes = self.rule_snapshot.get("stage_routes") or {}
        rule_ids = list(dict.fromkeys(routes.get("comment_audit") or []))
        return {f"CR{index:02d}": rule_id for index, rule_id in enumerate(rule_ids, start=1)}

    @staticmethod
    def _decode_comment_rule_codes(raw: dict, mapping: dict[str, str]) -> dict:
        """Restore stable rule IDs after validating model-facing comment codes."""
        decoded = dict(raw)
        rows = raw.get("comments") or raw.get("results") or raw.get("comment_results") or []
        if not isinstance(rows, list):
            decoded["comments"] = []
            return decoded
        restored_rows = []
        for original in rows:
            if not isinstance(original, dict):
                continue
            item = dict(original)
            code = str(item.get("rule_id") or item.get("rid") or "").strip()
            if code:
                if code not in mapping:
                    raise FusionAuditContractError(
                        f"comment_audit has an unknown rule code: {code!r}"
                    )
                item["rule_id"] = mapping[code]
                if "rid" in item:
                    item["rid"] = mapping[code]
            restored_rows.append(item)
        decoded["comments"] = restored_rows
        return decoded

    @staticmethod
    def _decode_comment_ids(raw: dict, comments: list[dict]) -> dict:
        mapping = {f"C{index:02d}": str(c["comment_id"]) for index, c in enumerate(comments, 1)}
        rows = raw.get("comments") or raw.get("results") or raw.get("comment_results") or []
        if not isinstance(rows, list):
            return {"comments": []}
        counts: dict[str, int] = {}
        for row in rows:
            if isinstance(row, dict):
                alias = str(row.get("id") or row.get("comment_id") or "")
                counts[alias] = counts.get(alias, 0) + 1
        decoded = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            alias = str(row.get("id") or row.get("comment_id") or "")
            if alias not in mapping or counts[alias] != 1:
                continue
            if row.get("id") and row.get("comment_id") and row["id"] != row["comment_id"]:
                continue
            restored = dict(row, id=mapping[alias])
            if "comment_id" in restored:
                restored["comment_id"] = mapping[alias]
            decoded.append(restored)
        return {"comments": decoded}

    def _write_comment_id_failure(self, subject, comments, raw, attempt, batch_label):
        folder = settings.outputs_dir / self.job_id / "comment_audit_failures"
        record = {"note_id": subject.note_id, "batch": batch_label, "attempt": attempt,
                  "mapping": {f"C{i:02d}": c["comment_id"] for i, c in enumerate(comments, 1)},
                  "rule_code_mapping": (
                      self._comment_rule_code_mapping()
                      if self._is_ruleset_v2()
                      else {}
                  ),
                  "response": raw}
        self._write_execution_json(folder / f"{subject.note_id}-{time_ns()}.json", record)

    @staticmethod
    def _empty_comment_audit_result() -> dict:
        return {
            "audit_status": "completed",
            "audit_source": "local_empty",
            "risk_score": 0,
            "risk_level": "none",
            "risk_library_id": "",
            "risk_library_label": "",
            "secondary_library_ids": [],
            "risk_type": "",
            "risk_basis": "无有效评论文本",
            "exemption_basis": "评论内容为空",
            "evidence_quote": "",
        }

    def _render_comment_audit_prompt(
        self,
        subject: AuditSubject,
        media_summary: str,
        comments: list[dict],
    ) -> str:
        def comment_text(value) -> str:
            if self._is_ruleset_v2():
                return self._comment_prompt_text(value)
            return self._truncate_text(value, 300)

        payload = {
            "post_context": {
                "title": self._truncate_text(subject.title, 180),
                "desc": self._truncate_text(subject.desc, 360),
                "media_type": "video" if subject.local_video_paths or subject.video_urls else "image",
                "media_summary": media_summary,
            },
            "audit_policy": self._compact_audit_policy(),
            "library_policies": self._active_library_policies(["comment"]),
            "comments": [
                {
                    "comment_id": f"C{index:02d}",
                    "source_text": comment_text(comment.get("source_text", "")),
                    "translation_required": bool(comment.get("translation_required")),
                    **(
                        {"translation_zh": comment_text(comment.get("translation_zh", ""))}
                        if comment.get("translation_zh")
                        else {}
                    ),
                }
                for index, comment in enumerate(comments, 1)
            ],
        }
        comment_template = str(
            (getattr(self, "prompt_profile_snapshot", {}) or {}).get(
                "comment_prompt_template"
            )
            or ""
        )
        if self._is_ruleset_v2() and comment_template:
            mapping = self._comment_rule_code_mapping()
            reverse = {value: key for key, value in mapping.items()}
            fixed_prompt = comment_template + self._comment_id_instructions()
            if reverse:
                pattern = (
                    r"(?<![A-Za-z0-9_.:-])(?:"
                    + "|".join(re.escape(value) for value in sorted(reverse, key=len, reverse=True))
                    + r")(?![A-Za-z0-9_.:-])"
                )
                fixed_prompt = re.sub(
                    pattern,
                    lambda match: reverse[match.group()],
                    fixed_prompt,
                )
            fixed_prompt = fixed_prompt.replace("stable rule_id", "本次短编号，例如CR01")
            fixed_prompt += (
                "\n规则编号协议 comment-rule-codes-v1：每个风险项的 rule_id 只能从下列短编号中准确选择，"
                "禁止自造、拼接、猜测或输出完整规则ID。必须满足该编号对应规则的必要条件；编号正确不代表风险成立，"
                "无明确风险时对应评论的 risk_level 应为 none 且不要填写规则编号。"
                "comment_id 使用 C01、C02 等评论编号，不能与规则编号混用。\n"
                + json.dumps({"allowed_rule_codes": list(mapping)}, ensure_ascii=False)
            )
            return self._render_v2_json_prompt(
                fixed_prompt,
                payload,
                limit=settings.comment_audit_prompt_max_chars,
                kind="comment",
            )
        return (
            "你是评论区逐条审核器。必须结合帖子标题、正文和媒体摘要，独立判断每一条评论，"
            "不要把多条评论聚成一个结论；一条评论可以独立触发召回。"
            "只能按 library_policies 中的风险库判断，引用、反讽、批判、否定、举报和正常讨论应在豁免依据中体现。\n"
            "仇恨歧视边界：以当前评论为主要依据；帖子上下文仅用于解析明确指代和确认内容中明确呈现的受保护身份，"
            "不得依据账号 IP/发布地、使用语言、昵称、服饰等弱线索或其他评论推断身份。区分身份攻击与行为评价："
            "对具体行为、事件或个人表现的批评，不因当事人的身份背景自动构成仇恨歧视；但对身份已明确的受保护群体"
            "或其成员实施强侮辱、非人化、性羞辱、排斥或威胁，仍应召回。\n"
            "语义与等级：只依据原文或可靠译文判断，不得补写原文没有的因果、谣言、排斥或煽动意图。"
            "疑问、转述或个人观察不自动违规，也不自动豁免，应按其实际表达判断。身份指向、翻译、因果或意图不确定时"
            "最多按低风险召回；高风险须有明确非人化、恶性谣言、暴力、驱逐或权利剥夺等强证据。"
            "仅因身份并置、疑问或观察而低风险召回时，t/rb 应写身份关联存疑或因果不明，不得标为恶性谣言或煽动。"
            "t/rb 必须与 q 及可靠译文一致，不得使用证据无法支持的结论。\n"
            "只输出合法 JSON，使用稀疏字段：\n"
            "{\"comments\":[{\"id\":\"原comment_id\",\"s\":0,\"zh\":\"仅需翻译时\"},"
            "{\"id\":\"原comment_id\",\"s\":80,\"lib\":\"主风险库id\","
            "\"sec\":[\"次风险库id\"],\"t\":\"短类别\",\"rb\":\"违规依据\","
            "\"eb\":\"仅有真实豁免时\",\"q\":\"最短关键原句\",\"zh\":\"仅需翻译时\"}]}\n"
            "字段含义：id=comment_id，s=score 0-100，lib=primary risk_library_id，sec=secondary_library_ids，"
            "t=risk_type，rb=risk_basis，eb=exemption_basis，q=evidence_quote，zh=translation_zh。\n"
            "要求：每个输入 comment_id 必须且只能输出一次。s=0 时只输出 id、s，"
            "translation_required=true 时再加 zh；不要输出 lib/sec/t/rb/eb/q。"
            "s>0 时必须输出 id/s/lib/t/rb/q；sec 仅在确有次风险库时输出，eb 仅在确有豁免或降级语境时输出。"
            "rb 不超过18字，eb 不超过14字；q 只能摘自 source_text，禁止改写，并保持最短。"
            "translation_required=true 时必须输出准确、自然、完整的 zh；"
            "translation_required=false 时省略 zh。不要输出空字符串、空数组或占位依据。\n"
            + self._comment_id_instructions()
            + "输入 JSON：\n"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )

    @staticmethod
    def _comment_prompt_text(value) -> str:
        return str(value or "").strip()[:300]

    def _render_v2_json_prompt(
        self,
        fixed_prompt: str,
        payload: dict,
        *,
        limit: int,
        kind: str,
    ) -> str:
        separator = "\n输入 JSON：\n"
        fixed_size = len(fixed_prompt) + len(separator)
        if limit > 0 and fixed_size > limit:
            raise FusionAuditContractError(
                f"{kind} fixed prompt exceeds runtime budget: {fixed_size}/{limit}"
            )
        value = json.loads(json.dumps(payload, ensure_ascii=False))

        def render() -> str:
            if kind == "fusion":
                # Recheck after each budget reduction: the shortened catalog is
                # the only set of IDs the model can legally select.
                visible_ids = {item.get("evidence_id") for item in value.get("evidence_catalog") or []}
                value["top_comments"] = [
                    item for item in value.get("top_comments") or []
                    if item.get("evidence_id") in visible_ids
                ]
            return fixed_prompt + separator + json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )

        prompt = render()
        if limit <= 0 or len(prompt) <= limit:
            return prompt
        original_size = len(prompt)
        if kind == "comment":
            post = value.get("post_context") or {}
            for text_limit in (220, 140, 90, 50, 24):
                post["title"] = self._truncate_text(post.get("title", ""), text_limit)
                post["desc"] = self._truncate_text(post.get("desc", ""), text_limit * 2)
                post["media_summary"] = self._truncate_text(
                    post.get("media_summary", ""), text_limit * 2
                )
                prompt = render()
                if len(prompt) <= limit:
                    break
        elif kind == "fusion":
            for keep_comments, keep_media, evidence_text, keep_evidence in (
                (10, 8, 120, 120),
                (5, 4, 80, 80),
                (2, 2, 48, 50),
                (0, 0, 24, 30),
            ):
                value["top_comments"] = (value.get("top_comments") or [])[:keep_comments]
                value["media_summaries"] = (value.get("media_summaries") or [])[:keep_media]
                compact_catalog = []
                for item in (value.get("evidence_catalog") or [])[:keep_evidence]:
                    compact = dict(item)
                    for key in (
                        "text",
                        "ocr_text_zh",
                        "translation_zh",
                        "visual_summary",
                        "reason",
                    ):
                        if compact.get(key):
                            compact[key] = self._truncate_text(compact[key], evidence_text)
                    compact_catalog.append(compact)
                value["evidence_catalog"] = compact_catalog
                post = value.get("post") or {}
                post["title"] = self._truncate_text(post.get("title", ""), evidence_text * 2)
                post["title_zh"] = self._truncate_text(post.get("title_zh", ""), evidence_text * 2)
                post["desc"] = self._truncate_text(post.get("desc", ""), evidence_text * 4)
                post["desc_zh"] = self._truncate_text(post.get("desc_zh", ""), evidence_text * 4)
                prompt = render()
                if len(prompt) <= limit:
                    break
        elif kind == "frame":
            text_keys = {
                "text",
                "text_zh",
                "source_text",
                "source_text_dolphin",
                "source_text_mms",
                "translation_zh",
                "summary",
                "description",
                "audit_goal",
            }

            def trim_frame_text(node, text_limit: int):
                if isinstance(node, list):
                    return [trim_frame_text(item, text_limit) for item in node]
                if not isinstance(node, dict):
                    return node
                return {
                    key: (
                        self._truncate_text(item, text_limit)
                        if key in text_keys and isinstance(item, str)
                        else trim_frame_text(item, text_limit)
                    )
                    for key, item in node.items()
                }

            for keep_chunks, text_limit in ((16, 180), (12, 120), (8, 80), (4, 48)):
                value["title"] = self._truncate_text(value.get("title", ""), text_limit)
                value["desc"] = self._truncate_text(value.get("desc", ""), text_limit * 2)
                value["ocr_chunks"] = trim_frame_text(
                    (value.get("ocr_chunks") or [])[:keep_chunks],
                    text_limit,
                )
                value["asr_chunks"] = trim_frame_text(
                    (value.get("asr_chunks") or [])[:keep_chunks],
                    text_limit,
                )
                prompt = render()
                if len(prompt) <= limit:
                    break
        if len(prompt) > limit:
            raise FusionAuditContractError(
                f"{kind} dynamic input cannot fit prompt budget: {len(prompt)}/{limit}"
            )
        job_store.log(
            self.job_id,
            f"{kind} Prompt 超过总长度上限，已裁剪动态输入："
            f"{original_size} -> {len(prompt)} / {limit} 字符",
        )
        return prompt

    def _normalize_comment_audit_results(self, raw: dict, comments: list[dict]) -> dict[str, dict]:
        valid = {
            str(comment.get("comment_id") or ""): comment
            for comment in comments
            if comment.get("comment_id")
        }
        rows = raw.get("comments") or raw.get("results") or raw.get("comment_results") or []
        if not isinstance(rows, list):
            return {}
        thresholds = self._active_thresholds()
        output: dict[str, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            comment_id = str(row.get("id") or row.get("comment_id") or "")
            source = valid.get(comment_id)
            if not source or comment_id in output:
                continue
            if row.get("audit_status") == "unreviewed":
                output.update(self._unreviewed_comment_batch([source], "model_abstained"))
                continue
            try:
                raw_score = row["s"] if "s" in row else row["score"]
                float(raw_score)
            except (KeyError, TypeError, ValueError):
                continue
            score = self._normalize_risk_score(raw_score, "none")
            v2_risk_level = "none"
            if self._is_ruleset_v2():
                try:
                    v2_risk_level = self._strict_v2_risk_level(
                        row.get("risk_level"),
                        field="comment_audit.risk_level",
                        allow_none=True,
                    )
                except FusionAuditContractError:
                    continue
            rule_id = self._normalize_stage_rule_id(
                row.get("rule_id") or row.get("rid"),
                "comment_audit",
            )
            if self._is_ruleset_v2() and v2_risk_level != "none" and not rule_id:
                continue
            matched_exemption_ids = self._normalize_matched_exemption_ids(
                rule_id,
                row.get("matched_exemption_ids"),
            )
            if self._is_ruleset_v2():
                if matched_exemption_ids:
                    v2_risk_level = "none"
                score = self._risk_score_for_level(v2_risk_level)
            elif matched_exemption_ids:
                score = 0
            quote = self._truncate_text(row.get("q") or row.get("evidence_quote", ""), 80)
            source_text = str(source.get("source_text") or "")
            if quote and quote not in source_text:
                quote = ""
            existing_translation = str(source.get("translation_zh") or "").strip()
            translation_zh = self._truncate_text(
                row.get("zh") or row.get("translation_zh") or existing_translation,
                300,
            )
            translation_required = bool(source.get("translation_required"))
            if translation_required and not translation_zh:
                continue
            risk_library_id = self._normalize_comment_library_id(row.get("lib") or row.get("risk_library_id"), score)
            policy = self._library_policy_by_id(risk_library_id)
            risk_library_label = self._truncate_text(
                policy.get("title")
                or row.get("risk_library_label")
                or risk_library_id,
                50,
            )
            if not risk_library_id:
                risk_library_label = ""
            try:
                risk_type = self._normalize_risk_type(row.get("t") or row.get("risk_type", ""), 50)
            except FusionAuditContractError:
                continue
            risk_basis = self._truncate_text(row.get("rb") or row.get("risk_basis", ""), 30)
            if self._is_ruleset_v2() and v2_risk_level != "none" and (
                not risk_library_id or not risk_type or not risk_basis or not quote
            ):
                continue
            secondary_library_ids = self._normalize_secondary_library_ids(
                row.get("sec") if "sec" in row else row.get("secondary_library_ids"),
                primary=risk_library_id,
            )
            normalized = {
                "audit_status": "completed",
                "risk_score": score,
                "risk_level": (
                    v2_risk_level
                    if self._is_ruleset_v2()
                    else self._level_from_score(score, thresholds)
                ),
                "risk_library_id": risk_library_id,
                "risk_library_label": risk_library_label,
                "secondary_library_ids": secondary_library_ids,
                "risk_type": risk_type,
                "risk_basis": risk_basis,
                "exemption_basis": self._truncate_text(row.get("eb") or row.get("exemption_basis", ""), 30),
                "evidence_quote": quote,
                "translation_zh": translation_zh,
                "translation_status": "completed" if translation_zh else "not_needed",
            }
            if self._is_ruleset_v2():
                normalized["rule_id"] = rule_id
                normalized["matched_exemption_ids"] = matched_exemption_ids
            if self._is_ruleset_v2() and score == 0:
                normalized.update({
                    "risk_library_id": "",
                    "risk_library_label": "",
                    "secondary_library_ids": [],
                    "risk_type": "",
                    "rule_id": "",
                    "risk_basis": "",
                    "evidence_quote": "",
                })
            output[comment_id] = normalized
        return output

    def _normalize_comment_library_id(self, value, score: int) -> str:
        if int(score or 0) <= 0:
            return ""
        target = str(value or "").strip()
        if not target:
            return ""
        valid = {
            str(policy.get("id") or "").strip()
            for policy in self._active_library_policies(["comment"])
            if policy.get("id")
        }
        return target if target in valid else ""

    def _normalize_secondary_library_ids(self, value, *, primary: str = "") -> list[str]:
        values = value if isinstance(value, list) else ([value] if value not in (None, "", [], {}) else [])
        valid = {
            str(policy.get("id") or "").strip()
            for policy in self._active_library_policies(["comment"])
            if policy.get("id")
        }
        out = []
        for item in values:
            library_id = str(item or "").strip()
            if library_id and library_id != primary and library_id in valid and library_id not in out:
                out.append(library_id)
        return out[:4]

    def _comment_audit_stats(self, comments: list[dict]) -> dict:
        thresholds = self._active_thresholds()
        review_threshold = int(thresholds.get("review", 40))
        completed = [item for item in comments if item.get("audit_status") == "completed"]
        rule_counts: dict[str, int] = {}
        for item in completed:
            rule_id = str(item.get("rule_id") or "")
            if int(item.get("risk_score") or 0) > 0 and rule_id:
                rule_counts[rule_id] = rule_counts.get(rule_id, 0) + 1
        from backend.domain.comment_audit import confirmed_comment_findings
        media_comments = [c for c in comments if c.get("media_contract_version")]
        media_stats = {}
        if media_comments:
            media_stats = {
                "incomplete_with_confirmed_risk": sum(c.get("audit_status") != "completed" and bool(confirmed_comment_findings(c)) for c in media_comments),
                "sampled_comments": sum(bool((c.get("coverage_summary") or {}).get("sampled_media")) for c in media_comments),
                "coverage_description": "GIF按最多9帧抽样；仅代表审核范围内判断",
            }
            for c in media_comments:
                if c.get("audit_status") == "completed":
                    for rule in {f["rule_id"] for f in confirmed_comment_findings(c)} - {c.get("rule_id")}:
                        rule_counts[rule] = rule_counts.get(rule, 0) + 1
        return {
            **media_stats,
            "total": len(comments),
            "completed": len(completed),
            "failed": len(comments) - len(completed),
            "translation_required": sum(
                item.get("translation_status") in {"completed", "failed"}
                for item in comments
                if item.get("translation_zh") or item.get("translation_error")
            ),
            "translation_completed": sum(item.get("translation_status") == "completed" for item in comments),
            "translation_failed": sum(item.get("translation_status") == "failed" for item in comments),
            "review_count": sum(int(item.get("risk_score") or 0) >= review_threshold for item in completed),
            "high_count": sum(item.get("risk_level") == "high" for item in completed),
            "max_score": max((int(item.get("risk_score") or 0) for item in completed), default=0),
            "level_counts": {level: sum(item.get("risk_level") == level for item in completed)
                             for level in ("none", "low", "medium", "high")},
            "rule_counts": rule_counts,
        }

    def _compact_audit_policy(self) -> dict:
        if self._is_ruleset_v2():
            return {
                "category": getattr(self.prompt_set, "category", "")
                if hasattr(self, "prompt_set")
                else "",
            }
        return {
            "category": getattr(self.prompt_set, "category", "") if hasattr(self, "prompt_set") else "",
            "thresholds": self._active_thresholds(),
            "rules": [
                {
                    "rule_id": rule.get("id") or rule.get("rule_id"),
                    "label": rule.get("label") or rule.get("rule"),
                    "category": rule.get("category") or rule.get("library_id"),
                    "source": rule.get("source"),
                    "score": rule.get("score"),
                }
                for rule in self._active_scoring_rules()[:40]
            ],
        }

    def _comment_evidence_items(self, comments: list[dict]) -> list[dict]:
        review_threshold = int(self._active_thresholds().get("review", 40))
        out = []
        for comment in comments:
            if comment.get("media_contract_version"):
                from backend.domain.comment_audit import confirmed_comment_findings
                for finding in confirmed_comment_findings(comment):
                    if finding.get("rule_id") not in self._stage_rule_ids("comment_audit"):
                        continue
                    out.append({**finding, "id": finding["evidence_id"],
                        "primary_modality": "comment", "modality": "comment",
                        "source": f"comment:{comment['comment_id']}",
                        "source_label": "评论图片" if finding.get("evidence_kind") == "media" else "评论",
                        "nickname": comment.get("nickname", ""),
                        "text": finding.get("visual_quote") or finding.get("text") or finding.get("reason", ""),
                        "evidence_risk_level": finding["risk_level"]})
                continue
            if comment.get("audit_status") != "completed":
                continue
            score = int(comment.get("risk_score") or 0)
            if (
                score <= 0
                if self._is_ruleset_v2()
                else score < review_threshold
            ):
                continue
            comment_id = str(comment.get("comment_id") or "")
            item = {
                "evidence_id": f"comment:{comment_id}",
                "id": f"comment:{comment_id}",
                "primary_modality": "comment",
                "modality": "comment",
                "source": f"comment:{comment_id}",
                "source_label": "评论",
                "comment_id": comment_id,
                "nickname": comment.get("nickname", ""),
                "text": comment.get("source_text") or comment.get("content") or "",
                "translation_zh": comment.get("translation_zh", ""),
                "risk_library_id": comment.get("risk_library_id", ""),
                "risk_library_label": comment.get("risk_library_label", ""),
                "secondary_library_ids": comment.get("secondary_library_ids") or [],
                "risk_type": comment.get("risk_type", ""),
                "reason": comment.get("risk_basis", ""),
                "exemption_basis": comment.get("exemption_basis", ""),
                "evidence_quote": comment.get("evidence_quote", ""),
                "risk_score": score,
                "evidence_risk_level": comment.get("risk_level", "none"),
            }
            if self._is_ruleset_v2():
                item["rule_id"] = comment.get("rule_id", "")
            out.append(item)
        return out

    def _format_frame_evidence_for_prompt(self, video_results: list[dict]) -> str:
        videos_out: list[dict] = []
        total_frames = 0
        for video_idx, video in enumerate(video_results, start=1):
            frames_out: list[dict] = []
            for frame_idx, frame in enumerate(video.get("frames") or [], start=1):
                total_frames += 1
                timestamp = float(frame.get("timestamp") or 0.0)
                item = {
                    "video": video_idx,
                    "frame": frame_idx,
                    "timestamp": round(timestamp, 2),
                    "visual_summary": self._truncate_text(
                        frame.get("visual_summary", ""),
                        settings.fusion_frame_summary_max_chars,
                    ),
                }
                risk_items = self._compact_risk_items(
                    frame.get("risk_items") or [],
                    application_stage="video_frame_evidence",
                )
                if risk_items:
                    item["risk_items"] = risk_items
                ocr_text = self._truncate_text(
                    frame.get("ocr_text", "") or self._first_external_ocr_value(frame, "text"),
                    settings.fusion_ocr_text_max_chars,
                )
                ocr_text_zh = self._truncate_text(
                    frame.get("ocr_text_zh", "") or self._first_external_ocr_value(frame, "text_zh"),
                    settings.fusion_ocr_text_max_chars,
                )
                if ocr_text or ocr_text_zh:
                    item["ocr_text"] = ocr_text
                    item["ocr_text_zh"] = ocr_text_zh
                    item["ocr_engine"] = frame.get("ocr_engine", "") or self._first_external_ocr_value(frame, "engine")
                external_ocr = self._compact_external_ocr(frame.get("external_ocr") or [])
                if external_ocr:
                    item["ocr"] = external_ocr
                    item["ocr_alignment_status"] = frame.get("ocr_alignment_status") or ""
                benign_context = self._truncate_text(frame.get("benign_context", ""), 120)
                if benign_context:
                    item["benign_context"] = benign_context
                frames_out.append(item)
            if frames_out:
                videos_out.append({"video": video_idx, "frames": frames_out})

        if not videos_out:
            return "（无视频关键帧分析）"

        text = json.dumps(videos_out, ensure_ascii=False, separators=(",", ":"))
        limit = settings.fusion_frame_evidence_max_chars
        if limit > 0 and len(text) > limit:
            text = self._trim_frame_evidence_to_limit(videos_out, limit, total_frames)
        return text

    def _compact_risk_items(
        self,
        risk_items: list[dict],
        *,
        application_stage: str = "",
    ) -> list[dict]:
        compact: list[dict] = []
        values = (
            self._filter_stage_risk_items(risk_items, application_stage)
            if application_stage
            else [item for item in risk_items if isinstance(item, dict)]
        )
        ordered = sorted(values, key=lambda item: _severity_rank(item.get("severity")), reverse=True)
        for item in ordered[: max(0, settings.fusion_frame_max_risk_items)]:
            row = {
                "severity": item.get("severity", ""),
                "risk_library_id": self._truncate_text(item.get("risk_library_id", ""), 40),
                "risk_library_label": self._truncate_text(item.get("risk_library_label", ""), 40),
                "risk_type": self._normalize_risk_type(item.get("risk_type", ""), 80),
                "evidence": self._truncate_text(item.get("evidence", ""), 140),
                "reason": self._truncate_text(item.get("reason", ""), 160),
            }
            rule_id = self._truncate_text(item.get("rule_id", ""), 120)
            if self._is_ruleset_v2() and rule_id:
                row["rule_id"] = rule_id
            compact.append(row)
        return compact

    def _compact_external_ocr(self, external_ocr: list[dict]) -> list[dict]:
        compact: list[dict] = []
        seen: set[str] = set()
        for item in external_ocr:
            text = self._truncate_text(item.get("text", ""), settings.fusion_ocr_text_max_chars)
            text_zh = self._truncate_text(item.get("text_zh", ""), settings.fusion_ocr_text_max_chars)
            key = "".join((text_zh or text).split()).lower()
            if not key or key in seen:
                continue
            seen.add(key)
            compact.append({
                "text_zh": text_zh,
                "text": text,
                "time_range": self._time_range(item.get("start_ts"), item.get("end_ts") or item.get("sample_ts")),
                "alignment_confidence": item.get("alignment_confidence"),
            })
            if len(compact) >= max(0, settings.fusion_frame_max_ocr_items):
                break
        return compact

    def _trim_frame_evidence_to_limit(self, videos_out: list[dict], limit: int, total_frames: int) -> str:
        trimmed: list[dict] = []
        kept_frames = 0
        for video in videos_out:
            video_copy = {"video": video.get("video"), "frames": []}
            for frame in video.get("frames") or []:
                candidate = [*trimmed]
                candidate_video = {"video": video_copy["video"], "frames": [*video_copy["frames"], frame]}
                candidate.append(candidate_video)
                candidate_text = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
                if len(candidate_text) > max(100, limit - 120):
                    break
                video_copy["frames"].append(frame)
                kept_frames += 1
            if video_copy["frames"]:
                trimmed.append(video_copy)
        omitted = max(0, total_frames - kept_frames)
        if omitted:
            trimmed.append({"omitted_frames": omitted, "reason": "融合输入长度限制，仅保留前部关键帧摘要"})
        return json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))

    def _normalize_risk_type(self, value, legacy_max_chars: int) -> str:
        profile = getattr(self, "prompt_profile_snapshot", {}) or {}
        content_driven = self._is_ruleset_v2() and any(
            isinstance(library, dict) and library.get("ruleset_content_driven") is True
            for library in profile.get("libraries") or []
        )
        if not content_driven:
            return self._truncate_text(value, legacy_max_chars)
        # Category identities must never pass through display normalization.
        if not isinstance(value, str) or len(value) > 100:
            raise FusionAuditContractError("risk_type must be a category identity of at most 100 characters")
        return value

    @staticmethod
    def _truncate_text(value, max_chars: int) -> str:
        text = str(value or "").strip()
        if max_chars <= 0 or len(text) <= max_chars:
            return text
        return text[:max_chars] + "…"

    @staticmethod
    def _time_range(start, end) -> str:
        try:
            start_f = float(start or 0.0)
            end_f = float(end if end is not None else start_f)
            return f"{start_f:.1f}-{end_f:.1f}s"
        except (TypeError, ValueError):
            return ""

    def _format_transcripts_for_prompt(self, video_results: list[dict]) -> str:
        """只把 segment 级文本与时间喂给融合模型，丢弃 word 级时间戳避免上下文爆炸。"""
        lines: list[str] = []
        for video in video_results:
            transcript = video.get("transcript") or {}
            translation_text = (transcript.get("text_zh") or "").strip()
            if translation_text:
                provider = (transcript.get("translation") or {}).get("provider", "translation")
                lines.append(f"[ASR中文译文/{provider}] {translation_text}")
            segments = transcript.get("segments") or []
            if segments:
                for seg in segments:
                    text = (seg.get("text") or "").strip()
                    text_zh = (seg.get("translation_zh") or "").strip()
                    if not text and not text_zh:
                        continue
                    start = seg.get("start") or 0.0
                    end = seg.get("end") or 0.0
                    lang = transcript.get("language") or "asr"
                    if text_zh and text:
                        lines.append(f"[ASR片段/{lang} {float(start):.1f}-{float(end):.1f}] {text_zh} / 原文:{text}")
                    else:
                        lines.append(f"[ASR原文/{lang} {float(start):.1f}-{float(end):.1f}] {text_zh or text}")
            else:
                text = (transcript.get("text") or "").strip()
                if text:
                    lang = transcript.get("language") or "asr"
                    lines.append(f"[ASR原文/{lang}] {text}")

        combined = "\n".join(lines).strip()
        if not combined:
            return "（无语音转写内容）"

        limit = settings.transcript_max_chars
        if limit > 0 and len(combined) > limit:
            original_len = len(combined)
            combined = combined[:limit] + f"\n…（转写过长，已截断，原始长度 {original_len} 字）"
        return combined

    def _format_video_ocr_tracks_for_prompt(self, video_results: list[dict]) -> str:
        lines: list[str] = []
        seen: set[str] = set()
        omitted = 0
        max_states = max(0, settings.fusion_max_ocr_states)
        for video in video_results:
            track = video.get("ocr_track") or {}
            for state in track.get("states", []) or []:
                text = self._truncate_text(state.get("text", ""), settings.fusion_ocr_text_max_chars)
                text_zh = self._truncate_text(state.get("text_zh", ""), settings.fusion_ocr_text_max_chars)
                if not text and not text_zh:
                    continue
                key = "".join((text_zh or text).split()).lower()
                if key in seen:
                    omitted += 1
                    continue
                seen.add(key)
                if len(lines) >= max_states:
                    omitted += 1
                    continue
                start = float(state.get("start_ts") or state.get("sample_ts") or 0.0)
                end = float(state.get("end_ts") or start)
                engine = state.get("engine") or "paddleocr_vl"
                if text_zh and text:
                    lines.append(f"[OCR/{engine} {start:.1f}-{end:.1f}] {text_zh} / 原文:{text}")
                elif text_zh:
                    lines.append(f"[OCR/{engine} {start:.1f}-{end:.1f}] {text_zh}")
                else:
                    lines.append(f"[OCR/{state.get('language_hint') or 'ug'} {start:.1f}-{end:.1f}] {text}")

        combined = "\n".join(lines).strip()
        if not combined:
            return "（无视频 OCR 文字）"
        if omitted:
            combined = f"{combined}\n…（OCR 文字已去重/截断，省略 {omitted} 条）"

        limit = settings.ocr_prompt_max_chars
        if limit > 0 and len(combined) > limit:
            original_len = len(combined)
            combined = combined[:limit] + f"\n…（视频 OCR 过长，已截断，原始长度 {original_len} 字）"
        return combined

    def _render_fusion_prompt(
        self,
        title: str,
        desc: str,
        comments: str,
        image_analyses: str,
        video_transcripts: str,
        video_ocr_tracks: str,
        frame_analyses: str,
    ) -> str:
        replacements = {
            "{title}": title,
            "{desc}": desc,
            "{comments}": comments,
            "{image_analyses}": image_analyses,
            "{video_transcripts}": video_transcripts,
            "{video_ocr_tracks}": video_ocr_tracks,
            "{frame_analyses}": frame_analyses,
        }
        extra_instruction = (
            "\n\n新视频证据结构说明：视频关键帧分析字段现在是紧凑 JSON，包含 "
            "video_text_context（全局 OCR/ASR 主旨文本）、video_visual_context（按 moment summary 拼接的整体画面理解）"
            "和 candidate_context（局部粗筛/精筛候选）。"
            "最终 evidence.source 可引用 image:<index>、video:<v>/moment:<m>、"
            "video_frame:<timestamp>、video_audio:<start-end>、comment:<id>。"
            "candidate_context 是局部候选，天然偏风险；最终判断必须优先结合标题、正文、"
            "video_text_context 和 video_visual_context 的整体主旨重新校准。"
            "如果只有 Moment 粗审怀疑、没有 Precise Sheet 明确证据，不要直接 reject/high，"
            "优先输出 review 或 low，并说明需要复核。"
            "若整体语境是揭秘、科普、反诈/反赌、违法犯罪警示、不能做或被骗曝光，"
            "且没有联系方式、群入口、二维码、平台入口、收益承诺、招募带做或接单交易路径，"
            "不要仅凭候选 OCR/ASR 中的黑话或流程词判 high/reject。"
        )
        prompt = self._compose_fusion_prompt(replacements, extra_instruction)
        limit = settings.fusion_prompt_max_chars
        if limit > 0 and len(prompt) > limit:
            original_len = len(prompt)
            prompt = self._trim_fusion_prompt_to_limit(replacements, extra_instruction, limit)
            job_store.log(
                self.job_id,
                f"融合 Prompt 超过总长度上限，已压缩：{original_len} -> {len(prompt)} / {limit} 字符",
            )
        return prompt

    @staticmethod
    def _fusion_visible_ids(prompt: str) -> set[str]:
        payload = json.loads(prompt.split("\n输入 JSON：\n", 1)[1])
        return {str(item["evidence_id"]) for item in payload.get("evidence_catalog") or [] if item.get("evidence_id")}

    @staticmethod
    def _representative_risk_comments(comments: list[dict], limit: int) -> list[dict]:
        ordered = sorted(comments, key=lambda item: int(item.get("risk_score") or 0), reverse=True)
        selected, remainder, groups = [], [], set()
        for item in ordered:
            group = (item.get("risk_level"), item.get("rule_id"))
            if group not in groups:
                groups.add(group)
                selected.append(item)
            else:
                remainder.append(item)
        return (selected + remainder)[:max(0, limit)]

    def _fusion_wire_codebook(self) -> dict:
        """Build deterministic wire-only codes from the frozen RuleSet snapshot."""
        rule_ids = list(
            dict.fromkeys(
                (self.rule_snapshot.get("stage_routes") or {}).get("fusion_audit")
                or []
            )
        )
        rule_codes = {
            f"FR{index:02d}": str(rule_id)
            for index, rule_id in enumerate(rule_ids, start=1)
            if str(rule_id).strip()
        }

        exemption_ids: list[str] = []
        for item in self.rule_snapshot.get("general_exemptions") or []:
            if not isinstance(item, dict):
                continue
            exemption_id = str(item.get("exemption_id") or "").strip()
            if exemption_id and exemption_id not in exemption_ids:
                exemption_ids.append(exemption_id)
        rules_by_id = {
            str(rule.get("rule_id") or ""): rule
            for rule in self.rule_snapshot.get("decision_rules") or []
            if isinstance(rule, dict)
        }
        for rule_id in rule_ids:
            rule = rules_by_id.get(str(rule_id)) or {}
            for item in rule.get("rule_exemptions") or []:
                if not isinstance(item, dict):
                    continue
                exemption_id = str(item.get("exemption_id") or "").strip()
                if exemption_id and exemption_id not in exemption_ids:
                    exemption_ids.append(exemption_id)
        exemption_codes = {
            f"EX{index:02d}": exemption_id
            for index, exemption_id in enumerate(exemption_ids, start=1)
        }
        exemption_code_by_id = {
            exemption_id: code for code, exemption_id in exemption_codes.items()
        }
        general_ids = {
            str(item.get("exemption_id") or "").strip()
            for item in self.rule_snapshot.get("general_exemptions") or []
            if isinstance(item, dict) and item.get("exemption_id")
        }
        allowed_exemption_codes: dict[str, list[str]] = {}
        for rule_code, rule_id in rule_codes.items():
            allowed_ids = set(general_ids)
            rule = rules_by_id.get(rule_id) or {}
            allowed_ids.update(
                str(item.get("exemption_id") or "").strip()
                for item in rule.get("rule_exemptions") or []
                if isinstance(item, dict) and item.get("exemption_id")
            )
            allowed_exemption_codes[rule_code] = [
                exemption_code_by_id[exemption_id]
                for exemption_id in exemption_ids
                if exemption_id in allowed_ids
            ]
        return {
            "rule_codes": rule_codes,
            "exemption_codes": exemption_codes,
            "allowed_exemption_codes": allowed_exemption_codes,
        }

    @staticmethod
    def _replace_exact_wire_ids(text: str, replacements: dict[str, str]) -> str:
        if not replacements:
            return text
        pattern = (
            r"(?<![A-Za-z0-9_.:-])(?:"
            + "|".join(
                re.escape(value)
                for value in sorted(replacements, key=len, reverse=True)
            )
            + r")(?![A-Za-z0-9_.:-])"
        )
        return re.sub(pattern, lambda match: replacements[match.group()], text)

    def _render_fusion_wire_template(self, template: str, codebook: dict) -> str:
        replacements = {
            stable_id: code
            for key in ("rule_codes", "exemption_codes")
            for code, stable_id in (codebook.get(key) or {}).items()
        }
        rendered = self._replace_exact_wire_ids(template, replacements)
        rendered = rendered.replace(
            "stable rule_id",
            "本次正式规则短码，例如FR01",
        ).replace(
            "实际命中的 exemption_id，可选",
            "实际命中的豁免短码，例如EX01，可选",
        )
        protocol = {
            "rule_codes": list((codebook.get("rule_codes") or {}).keys()),
            "exemption_codes": list((codebook.get("exemption_codes") or {}).keys()),
            "allowed_exemption_codes_by_rule": codebook.get(
                "allowed_exemption_codes"
            )
            or {},
        }
        return (
            rendered
            + "\n融合编号协议 fusion-wire-codes-v1：rule_matches[].rule_id 只能填写 FRxx；"
            "matched_exemption_ids 只能填写 EXxx。禁止输出完整稳定ID、交换两个字段或自造编号。"
            "豁免短码只有在 allowed_exemption_codes_by_rule 对应正式规则下才有效；"
            "命中豁免时仍需同时填写它所豁免的正式规则短码。\n"
            + json.dumps(protocol, ensure_ascii=False, separators=(",", ":"))
        )

    @staticmethod
    def _encode_fusion_payload_ids(value, codebook: dict):
        rule_code_by_id = {
            stable_id: code
            for code, stable_id in (codebook.get("rule_codes") or {}).items()
        }
        exemption_code_by_id = {
            stable_id: code
            for code, stable_id in (codebook.get("exemption_codes") or {}).items()
        }

        def encode(node):
            if isinstance(node, list):
                return [encode(item) for item in node]
            if not isinstance(node, dict):
                return node
            output = {}
            for key, item in node.items():
                if key == "rule_counts" and isinstance(item, dict):
                    output[key] = {
                        rule_code_by_id[rule_id]: count
                        for raw_rule_id, count in item.items()
                        for rule_id in [str(raw_rule_id or "").strip()]
                        if rule_id in rule_code_by_id
                    }
                    continue
                if key == "rule_id":
                    code = rule_code_by_id.get(str(item or "").strip())
                    if code:
                        output[key] = code
                    continue
                if key == "matched_exemption_ids":
                    output[key] = [
                        exemption_code_by_id[exemption_id]
                        for exemption_id in (
                            str(entry or "").strip() for entry in (item or [])
                        )
                        if exemption_id in exemption_code_by_id
                    ]
                    continue
                output[key] = encode(item)
            return output

        return encode(value)

    @staticmethod
    def _decode_fusion_wire_codes(raw: dict, codebook: dict) -> dict:
        if not isinstance(raw, dict):
            return raw
        raw_matches = raw.get("rule_matches")
        if "rule_matches" not in raw or not isinstance(raw_matches, list):
            return raw
        rule_codes = codebook.get("rule_codes") or {}
        exemption_codes = codebook.get("exemption_codes") or {}
        allowed = codebook.get("allowed_exemption_codes") or {}
        decoded = dict(raw)
        decoded_matches = []
        for original in raw_matches:
            if not isinstance(original, dict):
                decoded_matches.append(original)
                continue
            item = dict(original)
            rule_code = str(item.get("rule_id") or "").strip()
            if rule_code in exemption_codes:
                raise FusionAuditContractError(
                    f"fusion rule_id uses an exemption code: {rule_code!r}"
                )
            if rule_code not in rule_codes:
                raise FusionAuditContractError(
                    f"fusion rule_match has an unknown rule code: {rule_code!r}"
                )
            item["rule_id"] = rule_codes[rule_code]
            if "matched_exemption_ids" in item:
                values = item.get("matched_exemption_ids")
                if not isinstance(values, list):
                    raise FusionAuditContractError(
                        "fusion matched_exemption_ids must be an array"
                    )
                decoded_exemptions = []
                for value in values:
                    exemption_code = str(value or "").strip()
                    if exemption_code in rule_codes:
                        raise FusionAuditContractError(
                            "fusion matched_exemption_ids uses a rule code: "
                            f"{exemption_code!r}"
                        )
                    if exemption_code not in exemption_codes:
                        raise FusionAuditContractError(
                            "fusion has an unknown exemption code: "
                            f"{exemption_code!r}"
                        )
                    if exemption_code not in (allowed.get(rule_code) or []):
                        raise FusionAuditContractError(
                            f"fusion exemption code {exemption_code!r} is not allowed "
                            f"for rule code {rule_code!r}"
                        )
                    stable_id = exemption_codes[exemption_code]
                    if stable_id not in decoded_exemptions:
                        decoded_exemptions.append(stable_id)
                item["matched_exemption_ids"] = decoded_exemptions
            decoded_matches.append(item)
        decoded["rule_matches"] = decoded_matches
        return decoded

    def _render_compact_fusion_prompt(
        self,
        subject: AuditSubject,
        evidence_index: dict,
        comments: list[dict],
    ) -> str:
        catalog = evidence_index.get("evidence_catalog") or []
        compact_catalog = []
        for item in catalog:
            compact_catalog.append({
                key: item.get(key)
                for key in (
                    "evidence_id",
                    "source",
                    "primary_modality",
                    "risk_library_id",
                    "risk_library_label",
                    "secondary_library_ids",
                    "rule_id",
                    "risk_type",
                    "reason",
                    "risk_score",
                    "evidence_risk_level",
                    "comment_id",
                    "resource_id",
                    "frame_ids",
                    "evidence_kind",
                    "text",
                    "ocr_text_zh",
                    "translation_zh",
                    "visual_summary",
                    "start",
                    "end",
                )
                if item.get(key) not in (None, "", [], {})
            })
        media_summaries = [
            {
                "source": item.get("source"),
                "summary": self._truncate_text(item.get("visual_summary", ""), 120),
                "benign_context": self._truncate_text(item.get("benign_context", ""), 100),
            }
            for item in evidence_index.get("image_units") or []
            if item.get("visual_summary") or item.get("benign_context")
        ]
        media_summaries.extend({
            "source": item.get("source"),
            "summary": self._truncate_text(item.get("segment_summary", ""), 120),
            "score": item.get("segment_score", 0),
        } for item in evidence_index.get("segment_reviews") or []
            if item.get("audit_status") != "unreviewed")
        catalog_ids = {entry.get("evidence_id") for entry in catalog}
        completed_comments = []
        for item in comments:
            if item.get("media_contract_version"):
                candidates = [entry for entry in catalog
                              if entry.get("comment_id") == item.get("comment_id")
                              and "/finding:" in str(entry.get("evidence_id", ""))]
                if candidates:
                    best = max(candidates, key=lambda entry: int(entry.get("risk_score") or 0))
                    completed_comments.append({**item, "risk_score": best.get("risk_score", 0),
                        "risk_level": best.get("evidence_risk_level"), "rule_id": best.get("rule_id"),
                        "risk_basis": best.get("reason", ""),
                        "_representative_evidence_id": best["evidence_id"]})
            elif item.get("audit_status") == "completed" and (
                not self._is_ruleset_v2() or (int(item.get("risk_score") or 0) > 0
                    and f"comment:{item.get('comment_id')}" in catalog_ids)):
                completed_comments.append(item)
        top_comments = sorted(completed_comments, key=lambda item: int(item.get("risk_score") or 0),
                              reverse=True)[:max(0, settings.comment_fusion_top_k)]
        if self._is_ruleset_v2():
            top_comments = self._representative_risk_comments(completed_comments, settings.comment_fusion_top_k)
            selected_catalog = []
            for comment in top_comments:
                parent = str(comment.get("comment_id"))
                selected_catalog.extend(entry for entry in compact_catalog
                    if entry.get("evidence_id") == f"comment:{parent}"
                    or (entry.get("comment_id") == parent and "/finding:" in str(entry.get("evidence_id", ""))))
            compact_catalog = selected_catalog + [entry for entry in compact_catalog
                if not str(entry.get("evidence_id", "")).startswith("comment:")]
        scoring_rules = [
            {
                "rule_id": rule.get("id") or rule.get("rule_id"),
                "label": rule.get("label") or rule.get("rule"),
                "category": rule.get("category") or rule.get("library_id"),
                "score": rule.get("score"),
            }
            for rule in self._active_scoring_rules()
        ]
        payload = {
            "post": {
                "title": self._truncate_text(subject.title, 240),
                "title_zh": self._truncate_text(subject.title_zh, 240),
                "desc": self._truncate_text(subject.desc, 600),
                "desc_zh": self._truncate_text(subject.desc_zh, 600),
            },
            "audit_policy": self._compact_audit_policy(),
            "media_summaries": media_summaries,
            "evidence_catalog": compact_catalog,
            "comment_stats": self._comment_audit_stats(comments),
            "top_comments": [
                {
                    "evidence_id": item.get("_representative_evidence_id") or f"comment:{item.get('comment_id')}",
                    "comment_id": item.get("comment_id"),
                    "score": item.get("risk_score"),
                    "risk_library_id": item.get("risk_library_id", ""),
                    "risk_library_label": item.get("risk_library_label", ""),
                    "secondary_library_ids": item.get("secondary_library_ids") or [],
                    **(
                        {"rule_id": item.get("rule_id", "")}
                        if self._is_ruleset_v2()
                        else {}
                    ),
                    "risk_type": item.get("risk_type", ""),
                    "risk_basis": item.get("risk_basis", ""),
                    "exemption_basis": item.get("exemption_basis", ""),
                    "text": self._truncate_text(item.get("source_text") or item.get("content", ""), 180),
                    "translation_zh": self._truncate_text(item.get("translation_zh", ""), 180),
                }
                for item in top_comments
            ],
            "scoring_rules": scoring_rules,
        }
        if getattr(self, "_audit_gaps", []):
            payload["audit_gaps"] = self._audit_gaps
            payload["coverage_instruction"] = (
                "未审核部分不能视为无风险；只归纳已完成结果，不补造缺失阶段的判断。"
                "audit_gaps 是审核覆盖缺口，不是违规证据，也不能据此提高风险等级。"
                "没有已确认风险时 evidence_items 和 rule_matches 留空，不得把正常标题或正文填成风险证据；"
                "对已完成部分给出判断，并在 summary 说明未审核范围。程序根据实际失败记录标记部分完成、待人工复核。"
            )
        fusion_template = str(
            (getattr(self, "prompt_profile_snapshot", {}) or {}).get(
                "fusion_prompt_template"
            )
            or ""
        )
        if self._is_ruleset_v2() and fusion_template:
            codebook = self._fusion_wire_codebook()
            fusion_template = self._render_fusion_wire_template(
                fusion_template,
                codebook,
            )
            payload["scoring_rules"] = []
            payload["comment_fusion_contract"] = {
                "version": "risk-only-final-comments-v1",
                "instructions": (
                    "评论判断已完成，融合只归纳和选择代表证据，不复审或新增评论风险。"
                    "不得改变已保存的评论等级、rule_id、依据或豁免；需要改判须另走显式复审。"
                    "评论 evidence_items 仅返回 {evidence_id:目录ID}，不写等级或reason；"
                    "评论 rule_matches 省略，程序从已保存结果恢复全部风险评论的判断与依据。"
                    "如提供这些字段必须与原值完全相同。上述评论专用协议优先于通用输出示例。"
                    "comment_stats 是全量初审统计，包含未入选代表样本的评论；失败不算pass。"
                    "summary 不得将样本数量当全量，也不得否认已存在的风险评论。"
                    "整帖建议等级不低于评论初审最高等级；评论风险只建议review，不归责主帖作者。"
                    "其他模态继续结合风险证据与必要背景判断引用、反驳等语境。"
                ),
            }
            payload = self._encode_fusion_payload_ids(payload, codebook)
            return self._render_v2_json_prompt(
                fusion_template,
                payload,
                limit=settings.fusion_prompt_max_chars,
                kind="fusion",
            )
        return (
            "你是全帖审核融合器。只校准已有证据在跨分段和跨模态语境中的含义，不重新分析原始媒体。"
            "重点识别引用、反讽、批判、否定、新闻、科普和风险提示等豁免语境。"
            "评论是独立证据：单条中高风险评论可以触发整帖召回复核，但必须说明风险来源为评论区，"
            "不得把第三方评论直接归责为作者主帖风险；若作者迎合、引导、置顶或主帖证据形成闭环，再说明作者/主帖相关性。\n"
            "post 中 title_zh/desc_zh 是标题和正文的中文译文，应优先用于理解外文语义。"
            "content_title 必须生成8至18字中文短标题，即使原始标题为空也要根据摘要和媒体主旨生成，"
            "不得返回内容ID、审核结论或风险等级。\n"
            "只输出合法 JSON：\n"
            "{\"schema_version\":\"audit_fusion_v4\",\"content_title\":\"\",\"summary\":\"\","
            "\"decision_suggestion\":\"pass|review|reject\",\"risk_level_suggestion\":\"none|low|medium|high\","
            "\"primary_risk\":\"\",\"categories\":[],\"evidence_items\":[{\"evidence_id\":\"目录ID\","
            "\"evidence_risk_level\":\"low|medium|high\",\"reason\":\"短原因\"}],"
            "\"rule_matches\":[{\"rule_id\":\"规则ID\",\"evidence_ids\":[\"目录ID\"]}]}\n"
            "硬约束：evidence_items 和 rule_matches 只能选择 evidence_catalog 中存在的 evidence_id；"
            "evidence_items 只输出 evidence_risk_level 为 low、medium、high 的风险证据，"
            "安全或豁免上下文写入 summary，不得作为 none 证据输出；pass/none 时 evidence_items 和 rule_matches 必须为空数组。"
            "不要复制原文，不要创造新证据。只选择真正支撑风险结论的有限证据。summary 不超过80字，reason 不超过45字。\n"
            + "输入 JSON：\n"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )

    def _compose_fusion_prompt(self, replacements: dict[str, str], extra_instruction: str) -> str:
        prompt = self.prompt_set.fusion_prompt_template
        for token, value in replacements.items():
            prompt = prompt.replace(token, value)
        return prompt + extra_instruction

    def _trim_fusion_prompt_to_limit(
        self,
        replacements: dict[str, str],
        extra_instruction: str,
        limit: int,
    ) -> str:
        values = dict(replacements)

        def render() -> str:
            return self._compose_fusion_prompt(values, extra_instruction)

        prompt = render()
        if len(prompt) <= limit:
            return prompt

        values["{comments}"] = self._compact_comments_prompt_block(values.get("{comments}", ""), max_comments=24, max_chars=160)
        prompt = render()
        if len(prompt) <= limit:
            return prompt

        values["{image_analyses}"] = self._compact_image_analyses_prompt_block(
            values.get("{image_analyses}", ""),
            max_images=settings.max_images_per_note,
            text_chars=220,
            summary_chars=160,
            risk_limit=2,
        )
        prompt = render()
        if len(prompt) <= limit:
            return prompt

        values["{comments}"] = self._compact_comments_prompt_block(values.get("{comments}", ""), max_comments=12, max_chars=120)
        values["{image_analyses}"] = self._compact_image_analyses_prompt_block(
            values.get("{image_analyses}", ""),
            max_images=min(2, settings.max_images_per_note),
            text_chars=140,
            summary_chars=100,
            risk_limit=1,
        )
        prompt = render()
        if len(prompt) <= limit:
            return prompt

        values["{frame_analyses}"] = self._compact_video_context_prompt_block(
            values.get("{frame_analyses}", ""),
            candidate_limit=max(2, VIDEO_CANDIDATE_CONTEXT_MAX_ITEMS // 2),
            text_chars=1200,
            visual_chars=700,
            local_text_limit=2,
            risk_limit=2,
        )
        prompt = render()
        if len(prompt) <= limit:
            return prompt

        values["{frame_analyses}"] = self._compact_video_context_prompt_block(
            values.get("{frame_analyses}", ""),
            candidate_limit=2,
            text_chars=700,
            visual_chars=400,
            local_text_limit=1,
            risk_limit=1,
        )
        values["{desc}"] = self._truncate_prompt_block(values.get("{desc}", ""), 1200, "正文")
        prompt = render()
        if len(prompt) <= limit:
            return prompt

        minimums = {
            "{frame_analyses}": 1200,
            "{image_analyses}": 600,
            "{comments}": 500,
            "{desc}": 500,
            "{title}": 160,
        }
        while len(prompt) > limit:
            reducible = [
                (token, len(values.get(token, "")))
                for token, minimum in minimums.items()
                if len(values.get(token, "")) > minimum
            ]
            if not reducible:
                break
            token, current_len = max(reducible, key=lambda item: item[1])
            next_len = max(minimums[token], current_len // 2)
            values[token] = self._truncate_prompt_block(values.get(token, ""), next_len, token.strip("{}"))
            prompt = render()

        if len(prompt) <= limit:
            return prompt
        return prompt[: max(0, limit - 80)] + f"\n…（融合 Prompt 仍超过总长度上限，已硬截断到 {limit} 字符）"

    def _compact_comments_prompt_block(self, value: str, *, max_comments: int, max_chars: int) -> str:
        text = str(value or "").strip()
        if not text or text == "（无评论）":
            return text or "（无评论）"
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return self._truncate_prompt_block(text, max_comments * max_chars + 300, "评论")
        comments = payload.get("comments") if isinstance(payload, dict) else None
        if not isinstance(comments, list):
            return self._truncate_prompt_block(text, max_comments * max_chars + 300, "评论")
        compact = []
        for comment in comments[: max(0, max_comments)]:
            if not isinstance(comment, dict):
                continue
            comment_text = self._truncate_text(comment.get("text", ""), max_chars)
            if not comment_text:
                continue
            compact.append({
                "comment_id": str(comment.get("comment_id") or ""),
                "text": comment_text,
            })
        return json.dumps({
            "comments": compact,
            "comment_count": payload.get("comment_count", len(comments)),
            "included_count": len(compact),
            "truncated_for_prompt": True,
        }, ensure_ascii=False, separators=(",", ":"))

    def _compact_image_analyses_prompt_block(
        self,
        value: str,
        *,
        max_images: int,
        text_chars: int,
        summary_chars: int,
        risk_limit: int,
    ) -> str:
        text = str(value or "").strip()
        if not text:
            return "[]"
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return self._truncate_prompt_block(text, max(800, max_images * (text_chars + summary_chars + 220)), "图片分析")
        if isinstance(payload, dict) and isinstance(payload.get("images"), list):
            images = payload.get("images") or []
            image_count = payload.get("image_count", len(images))
        elif isinstance(payload, list):
            images = payload
            image_count = len(images)
        else:
            return self._truncate_prompt_block(text, max(800, max_images * (text_chars + summary_chars + 220)), "图片分析")
        if not isinstance(images, list):
            return self._truncate_prompt_block(text, max(800, max_images * (text_chars + summary_chars + 220)), "图片分析")
        compact = []
        for image in images[: max(0, max_images)]:
            if not isinstance(image, dict):
                continue
            item = {
                "source": image.get("source") or image.get("evidence_id") or f"image:{image.get('index', len(compact))}",
                "index": image.get("index"),
            }
            summary = self._truncate_text(image.get("visual_summary", ""), summary_chars)
            if summary:
                item["visual_summary"] = summary
            safe = self._truncate_text(image.get("benign_context", ""), summary_chars)
            if safe:
                item["benign_context"] = safe
            ocr_text = self._truncate_text(image.get("ocr_text_zh") or image.get("ocr_text") or "", text_chars)
            if ocr_text:
                item["ocr_text"] = ocr_text
            risks = self._compact_risk_items(
                (image.get("risk_items") or [])[: max(0, risk_limit)],
                application_stage="image_evidence",
            )
            if risks:
                item["risk_items"] = risks
            error = self._truncate_text(image.get("error", ""), 120)
            if error:
                item["error"] = error
            compact.append(item)
        return json.dumps({
            "images": compact,
            "image_count": image_count,
            "included_count": len(compact),
            "truncated_for_prompt": True,
        }, ensure_ascii=False, separators=(",", ":"))

    def _compact_video_context_prompt_block(
        self,
        value: str,
        *,
        candidate_limit: int,
        text_chars: int,
        visual_chars: int,
        local_text_limit: int,
        risk_limit: int,
    ) -> str:
        text = str(value or "").strip()
        if not text:
            return "{}"
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return self._truncate_prompt_block(text, max(1200, text_chars * 2 + visual_chars), "视频证据")
        if not isinstance(payload, dict):
            return self._truncate_prompt_block(text, max(1200, text_chars * 2 + visual_chars), "视频证据")
        text_context = payload.get("video_text_context") if isinstance(payload.get("video_text_context"), dict) else {}
        compact = {
            "video_text_context": {
                "ocr_global_text": self._truncate_text(text_context.get("ocr_global_text", ""), text_chars),
                "asr_global_text": self._truncate_text(text_context.get("asr_global_text", ""), text_chars),
            },
            "video_visual_context": self._truncate_text(payload.get("video_visual_context", ""), visual_chars),
            "candidate_context": [],
            "truncated_for_prompt": True,
        }
        for candidate in (payload.get("candidate_context") or [])[: max(0, candidate_limit)]:
            if not isinstance(candidate, dict):
                continue
            visual = candidate.get("visual") if isinstance(candidate.get("visual"), dict) else {}
            compact_candidate = {
                "candidate_id": candidate.get("candidate_id", ""),
                "moment": candidate.get("moment", ""),
                "center_source": candidate.get("center_source", ""),
                "visual": {
                    "summary": self._truncate_text(visual.get("summary", ""), 100),
                    "safe": self._truncate_text(visual.get("safe", ""), 100),
                    "risks": self._compact_candidate_risks(visual.get("risks") or [], risk_limit),
                },
                "ocr": self._compact_source_text_items(candidate.get("ocr") or [], local_text_limit, 100),
                "asr": self._compact_source_text_items(candidate.get("asr") or [], local_text_limit, 140),
            }
            compact["candidate_context"].append(compact_candidate)
        return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))

    def _compact_candidate_risks(self, risks: list[dict], limit: int) -> list[dict]:
        compact = []
        for risk in risks[: max(0, limit)]:
            if not isinstance(risk, dict):
                continue
            compact.append({
                "source": risk.get("source", ""),
                "level": risk.get("level", ""),
                "type": self._truncate_text(risk.get("type", ""), 50),
                "text": self._truncate_text(risk.get("text", ""), 80),
                "reason": self._truncate_text(risk.get("reason", ""), 80),
            })
        return compact

    def _compact_source_text_items(self, items: list[dict], limit: int, max_chars: int) -> list[dict]:
        compact = []
        for item in items[: max(0, limit)]:
            if not isinstance(item, dict):
                continue
            text = self._truncate_text(item.get("text", ""), max_chars)
            if not text:
                continue
            compact.append({
                "source": item.get("source", ""),
                "text": text,
            })
        return compact

    def _truncate_prompt_block(self, value: str, max_chars: int, label: str) -> str:
        text = str(value or "")
        if max_chars <= 0 or len(text) <= max_chars:
            return text
        suffix = f"\n…（{label}过长，已为控制融合 Prompt 截断，原始长度 {len(text)} 字）"
        if max_chars <= len(suffix) + 20:
            return text[:max_chars]
        return text[: max_chars - len(suffix)] + suffix

    def _run_image_audit(
        self,
        subject: AuditSubject,
        image_source: Path | str,
        *,
        evidence_id: str,
    ) -> tuple[dict, list[str]]:
        """Decode V2 image rule codes, retaining a trace and correcting once."""
        authoritative_m3 = bool(getattr(self, "authoritative_m3", False))
        is_v2 = self._is_ruleset_v2()
        attempts = 2 if authoritative_m3 and is_v2 else 1
        base_prompt = self.prompt_set.image_prompt
        rule_code_mapping = self._image_rule_code_mapping() if is_v2 else {}
        if rule_code_mapping:
            reverse = {rule_id: code for code, rule_id in rule_code_mapping.items()}
            pattern = (
                r"(?<![A-Za-z0-9_.:-])(?:"
                + "|".join(
                    re.escape(rule_id)
                    for rule_id in sorted(reverse, key=len, reverse=True)
                )
                + r")(?![A-Za-z0-9_.:-])"
            )
            base_prompt = re.sub(
                pattern,
                lambda match: reverse[match.group()],
                base_prompt,
            )
            base_prompt = base_prompt.replace(
                "上述 stable rule_id", "本次短编号，例如IR01"
            ).replace("stable rule_id", "本次短编号，例如IR01")
        if is_v2:
            base_prompt += (
                "\n规则编号协议 image-rule-codes-v1：每个风险项的 rule_id "
                "只能从下列短编号中准确选择，禁止自造、拼接、猜测或输出完整"
                "规则ID。必须满足该编号对应规则的必要条件；编号正确不代表风险"
                "成立，无明确风险时 risk_items 为空。豁免ID保持原格式。\n"
                + json.dumps(
                    {"allowed_rule_codes": list(rule_code_mapping)},
                    ensure_ascii=False,
                )
            )
        request_prompt = base_prompt
        allowed_rule_ids = sorted(self._stage_rule_ids("image_evidence"))

        trace_id = str(time_ns())
        diagnostic_paths: list[str] = []
        write_errors: list[dict] = []
        for attempt in range(1, attempts + 1):
            raw_analysis = None
            phase = "provider_call"
            diagnostic = {
                "protocol": "image-rule-codes-v1",
                "trace_id": trace_id,
                "attempt": attempt,
                "evidence_id": evidence_id,
                "note_id": subject.note_id,
                "image_source": str(image_source),
                "model": settings.qwen_image_audit_model,
                "audit_config_revision_id": str(
                    getattr(self, "audit_config_revision_id", "") or ""
                ),
                "ruleset_ref": dict(self.rule_snapshot.get("ruleset_ref") or {}),
                "rule_code_mapping": rule_code_mapping,
                "allowed_rule_codes": list(rule_code_mapping),
                "allowed_rule_ids": allowed_rule_ids,
                "request_prompt": request_prompt,
                "status": "started",
            }
            self._save_image_audit_trace(
                subject, diagnostic, "image_attempts", diagnostic_paths, write_errors
            )
            try:
                raw_analysis = self.qwen.analyze_image(
                    image_source,
                    request_prompt,
                    model=settings.qwen_image_audit_model,
                )
                diagnostic.update(
                    parsed_response=raw_analysis,
                    raw_provider_response=self._image_raw_response(),
                    status="response_received",
                )
                # Save before any validation/decoding can raise or mutate fields.
                self._save_image_audit_trace(
                    subject, diagnostic, "image_attempts", diagnostic_paths, write_errors
                )
                phase = "contract_validation"
                analysis = raw_analysis
                analysis = (
                    self._validated_authoritative_visual_response(
                        analysis, response_contract="image"
                    )
                    if authoritative_m3
                    else dict(analysis or {})
                )
                if is_v2:
                    analysis = self._decode_image_rule_codes(
                        analysis, rule_code_mapping
                    )
                raw_risk_items = analysis.get("risk_items")
                analysis["risk_items"] = self._filter_stage_risk_items(
                    raw_risk_items,
                    "image_evidence",
                )
                matched_exemption_ids = self._matched_stage_exemption_ids(
                    raw_risk_items,
                    "image_evidence",
                )
            except Exception as exc:
                chain = []
                cause = exc
                while cause is not None and id(cause) not in {id(e) for e in chain}:
                    chain.append(cause)
                    cause = cause.__cause__ or cause.__context__
                contract_error = next(
                    (e for e in chain if isinstance(e, FusionAuditContractError)), None
                )
                if phase == "contract_validation" and isinstance(exc, AuditProviderCallError):
                    contract_error = FusionAuditContractError(str(exc))
                retry = bool(
                    authoritative_m3 and is_v2 and attempt < attempts
                    and contract_error is not None
                )
                returned_rule_codes = [
                    str(item.get("rule_id") or item.get("id") or "")
                    for item in (
                        raw_analysis.get("risk_items")
                        if isinstance(raw_analysis, dict)
                        and isinstance(raw_analysis.get("risk_items"), list)
                        else []
                    )
                    if isinstance(item, dict)
                ]
                diagnostic.update({
                    "status": "failed",
                    "phase": phase,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "cause_types": [type(e).__name__ for e in chain],
                    "traceback": "".join(traceback.format_exception(exc)),
                    "will_retry": retry,
                    "returned_rule_codes": returned_rule_codes,
                    "decoded_rule_ids": [
                        rule_code_mapping.get(code, "")
                        for code in returned_rule_codes
                    ],
                    "raw_provider_response": self._image_raw_response(),
                    "parsed_response": raw_analysis,
                })
                self._save_image_audit_trace(
                    subject, diagnostic, "image_attempts", diagnostic_paths, write_errors
                )
                saved = self._save_image_audit_trace(
                    subject, diagnostic, "image_failures", diagnostic_paths, write_errors
                )
                exc.diagnostic_paths = list(diagnostic_paths)
                exc.diagnostic_write_errors = list(write_errors)
                job_store.log(
                    self.job_id,
                    f"笔记 {subject.note_id}：图片 {evidence_id} 审核失败 "
                    f"{attempt}/{attempts}，phase={phase}，error_type={type(exc).__name__}，"
                    + (f"诊断={saved}" if saved else "诊断写入失败"),
                )
                if is_content_blocked(exc):
                    gap = self._record_audit_gap(exc, stage="image_audit", label=f"图片 {evidence_id} 审核",
                                                 source=evidence_id, note_id=subject.note_id)
                    return {"audit_status": "unreviewed", "audit_gap": gap}, []
                if not retry:
                    if contract_error is not None and contract_error is not exc:
                        normalized = FusionAuditContractError(str(contract_error))
                        normalized.diagnostic_paths = list(diagnostic_paths)
                        normalized.diagnostic_write_errors = list(write_errors)
                        raise normalized from exc
                    raise
                request_prompt = base_prompt + (
                    "\n上次输出未通过程序校验。请只纠正规则编号或 JSON 字段合同，"
                    "保留有依据的风险判断；不能以删除已有风险项代替修正规则编号。"
                    "risk_items[].rule_id 只能从 allowed_rule_codes 中选择，无明确风险时"
                    "才返回空数组。只输出完整 JSON。\n"
                    + json.dumps(
                        {
                            "error": str(exc),
                            "returned_rule_codes": returned_rule_codes,
                            "allowed_rule_codes": list(rule_code_mapping),
                        },
                        ensure_ascii=False,
                    )
                )
                continue
            diagnostic.update(status="completed", decoded_response=analysis)
            self._save_image_audit_trace(
                subject, diagnostic, "image_attempts", diagnostic_paths, write_errors
            )
            return analysis, matched_exemption_ids

        raise AssertionError("unreachable")

    def _image_raw_response(self):
        capture = getattr(self.qwen, "last_raw_response", None)
        try:
            return capture() if callable(capture) else None
        except Exception as exc:
            return {"capture_error_type": type(exc).__name__}

    def _save_image_audit_trace(
        self, subject, diagnostic, folder_name, paths, write_errors
    ) -> str | None:
        """Atomic private files; a diagnostics failure must not hide audit errors."""
        folder = settings.outputs_dir / self.job_id / "assets" / subject.note_id / folder_name
        path = folder / f"attempt-{diagnostic['attempt']}-{diagnostic['trace_id']}.json"
        return self._save_audit_trace(
            path, diagnostic, paths, write_errors, label=f"笔记 {subject.note_id}：图片"
        )

    def _save_audit_trace(self, path, diagnostic, paths, write_errors, *, label) -> str | None:
        """Share private atomic diagnostic writes without hiding audit failures."""
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump(diagnostic, stream, ensure_ascii=False, indent=2, default=str)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            if str(path) not in paths:
                paths.append(str(path))
            return str(path)
        except Exception as exc:
            write_errors.append({"path": str(path), "error_type": type(exc).__name__})
            try:
                job_store.log(
                    self.job_id,
                    f"{label}诊断写入失败，path={path}，error_type={type(exc).__name__}",
                    level="warning",
                )
            except Exception:
                # Diagnostic logging is best effort, just like the file write.
                pass
            return None
        finally:
            if temporary is not None and temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass

    def _image_rule_code_mapping(self) -> dict[str, str]:
        """Bind short model-facing codes to this request's frozen image rules."""
        routes = self.rule_snapshot.get("stage_routes") or {}
        rule_ids = list(dict.fromkeys(routes.get("image_evidence") or []))
        return {
            f"IR{index:02d}": str(rule_id)
            for index, rule_id in enumerate(rule_ids, start=1)
            if str(rule_id).strip()
        }

    @staticmethod
    def _decode_image_rule_codes(raw: dict, mapping: dict[str, str]) -> dict:
        """Restore stable image rule IDs without guessing unknown model codes."""
        decoded = dict(raw)
        values = raw.get("risk_items")
        if not isinstance(values, list):
            raise FusionAuditContractError("image_evidence risk_items is not a list")
        restored = []
        for original in values:
            if not isinstance(original, dict):
                raise FusionAuditContractError(
                    "image_evidence has a non-object risk item"
                )
            item = dict(original)
            code = str(item.get("rule_id") or item.get("id") or "").strip()
            if code:
                if code not in mapping:
                    raise FusionAuditContractError(
                        f"image_evidence has an unknown rule code: {code!r}"
                    )
                item["rule_id"] = mapping[code]
                if "id" in item:
                    item["id"] = mapping[code]
            restored.append(item)
        decoded["risk_items"] = restored
        return decoded

    def _download_subject_media(self, subject: AuditSubject, url: str, target: Path):
        job = job_store.get(self.job_id) or {}
        owner_id = str(job.get("owner_user_id") or "local-user")
        route_context = getattr(getattr(self, "_media_route_context", None), "value", None)
        if (getattr(self, "_geographic_entry", False) or getattr(self, "_triage_local_media", False)
                or subject.media_readiness is not None):
            # Selected media must be ready before the producer releases its
            # source route. An audit consumer never performs platform network I/O.
            raise CollectionRouteError("SUPPLEMENT_DEFERRED")
        route_context = route_context or getattr(self, "_collection_route_context", None)
        configured_account = crawler_account_store.get(str(job.get("crawler_account_id") or ""))
        required_route = bool((job.get("control") or {}).get("collection_proxy_required") or
                              job.get("proxy_required") or (configured_account or {}).get("proxy_required"))
        return download_url_with_error(
            url, target, platform=subject.platform, referer=subject.url,
            collection_route_provenance=subject.collection_route_provenance,
            owner_id=owner_id, execution_id=self.job_id,
            route_context=route_context, required_route=required_route,
            direct_egress_pin=getattr(self, "_direct_egress_pin", None),
        )

    def _analyze_images(self, subject: AuditSubject, image_dir: Path) -> list[dict]:
        authoritative_m3 = bool(getattr(self, "authoritative_m3", False))
        results = []
        job_root = settings.outputs_dir / self.job_id
        local_images = [Path(path) for path in subject.local_image_paths if Path(path).exists()]
        local_limit = min(len(local_images), settings.max_images_per_note)
        local_candidates = []
        for idx, image_path in enumerate(local_images[: settings.max_images_per_note]):
            job_store.log(self.job_id, f"笔记 {subject.note_id}：分析本地图片 {idx + 1}/{local_limit}")
            analysis_path = self._stage_local_image(image_path, image_dir, idx)
            local_candidates.append({
                "index": idx,
                "analysis_path": analysis_path,
                "original_path": image_path,
            })
        local_ocr = self._scan_image_ocr_batch(subject.note_id, local_candidates)
        for item in local_candidates:
            idx = item["index"]
            analysis_path = item["analysis_path"]
            image_path = item["original_path"]
            ocr_fields = self._image_ocr_fields(local_ocr.get(idx) or {})
            try:
                analysis, matched_exemption_ids = self._run_image_audit(
                    subject,
                    analysis_path,
                    evidence_id=f"image:{idx}",
                )
                if matched_exemption_ids:
                    analysis["matched_exemption_ids"] = matched_exemption_ids
                results.append({
                    "index": idx,
                    "evidence_id": f"image:{idx}",
                    "url": "",
                    "local_path": str(analysis_path),
                    "asset_rel": self._to_job_rel(str(analysis_path), job_root),
                    "original_path": str(image_path),
                    "source": "local",
                    **analysis,
                    **ocr_fields,
                })
            except CollectionRouteError:
                raise
            except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                raise
            except Exception as exc:
                if authoritative_m3:
                    if isinstance(
                        exc, (AuditProviderCallError, FusionAuditContractError)
                    ):
                        raise
                    raise AuditProviderCallError(
                        f"visual Provider failed for local image: {exc}"
                    ) from exc
                job_store.log(self.job_id, f"笔记 {subject.note_id}：本地图片 {idx + 1} 分析失败：{exc}")
                results.append({
                    "index": idx,
                    "evidence_id": f"image:{idx}",
                    "url": "",
                    "local_path": str(analysis_path),
                    "asset_rel": self._to_job_rel(str(analysis_path), job_root),
                    "original_path": str(image_path),
                    "source": "local",
                    "error": str(exc),
                    **ocr_fields,
                })

        if results:
            return results

        remote_limit = min(len(subject.image_urls), settings.max_images_per_note)
        remote_candidates = []
        for idx, url in enumerate(subject.image_urls[: settings.max_images_per_note]):
            job_store.log(self.job_id, f"笔记 {subject.note_id}：下载并分析远程图片 {idx + 1}/{remote_limit}")
            target = image_dir / safe_filename_from_url(url, f"image_{idx:02d}")
            local = self._download_subject_media(subject, url, target).path
            if local is None and (getattr(settings, "crawler_proxy_enabled", False) or
                                  (subject.collection_route_provenance or {}).get("route_mode") == "proxy_required"):
                raise CollectionRouteError("SUPPLEMENT_DEFERRED")
            remote_candidates.append({
                "index": idx,
                "url": url,
                "local": local,
                "image_source": str(local or url),
            })
        remote_ocr = self._scan_image_ocr_batch(
            subject.note_id,
            [
                {"index": item["index"], "analysis_path": item["local"]}
                for item in remote_candidates
                if item.get("local")
            ],
        )
        for item in remote_candidates:
            idx = item["index"]
            url = item["url"]
            local = item.get("local")
            image_source = item["image_source"]
            ocr_fields = self._image_ocr_fields(remote_ocr.get(idx) or {})
            try:
                analysis, matched_exemption_ids = self._run_image_audit(
                    subject,
                    image_source,
                    evidence_id=f"image:{idx}",
                )
                if matched_exemption_ids:
                    analysis["matched_exemption_ids"] = matched_exemption_ids
                results.append({
                    "index": idx,
                    "evidence_id": f"image:{idx}",
                    "url": url,
                    "local_path": str(local) if local else "",
                    "asset_rel": self._to_job_rel(str(local), job_root) if local else None,
                    "source": "download",
                    **analysis,
                    **ocr_fields,
                })
            except CollectionRouteError:
                raise
            except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                raise
            except Exception as exc:
                if authoritative_m3:
                    if isinstance(
                        exc, (AuditProviderCallError, FusionAuditContractError)
                    ):
                        raise
                    raise AuditProviderCallError(
                        f"visual Provider failed for remote image: {exc}"
                    ) from exc
                job_store.log(self.job_id, f"笔记 {subject.note_id}：远程图片 {idx + 1} 分析失败：{exc}")
                results.append({
                    "index": idx,
                    "evidence_id": f"image:{idx}",
                    "url": url,
                    "local_path": str(local) if local else "",
                    "asset_rel": self._to_job_rel(str(local), job_root) if local else None,
                    "source": "download",
                    "error": str(exc),
                    **ocr_fields,
                })
        return results

    def _scan_image_ocr_batch(self, note_id: str, candidates: list[dict]) -> dict[int, dict]:
        if not settings.ocr_enabled or not candidates:
            return {}
        workers = max(1, settings.ocr_concurrency)
        results: dict[int, dict] = {}

        def scan(candidate: dict) -> tuple[int, dict]:
            idx = int(candidate.get("index") or 0)
            path = candidate.get("analysis_path")
            if not path:
                return idx, {}
            return idx, self.ocr.scan_image(
                Path(path),
                state_id=f"{note_id}_image_{idx:04d}",
                log=lambda message: job_store.log(self.job_id, f"笔记 {note_id}：{message}"),
            )

        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_map = {executor.submit(scan, candidate): candidate for candidate in candidates}
            for future in as_completed(future_map):
                candidate = future_map[future]
                idx = int(candidate.get("index") or 0)
                try:
                    _, result = future.result()
                except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                    raise
                except Exception as exc:
                    if is_content_blocked(exc):
                        self._record_audit_gap(exc, stage="ocr_extraction", label=f"图片 {idx + 1} OCR 识别",
                                               source=f"image:{idx}", note_id=note_id)
                    result = {
                        "text": "",
                        "text_zh": "",
                        "engine": settings.ocr_engine,
                        "language_hint": settings.ocr_language_hint,
                        "confidence": 0.0,
                        "error": str(exc),
                    }
                if result.get("error_code") == "audit_content_blocked":
                    self._record_audit_gap(QwenContentBlockedError(), stage="ocr_extraction",
                                           label=f"图片 {idx + 1} OCR 识别", source=f"image:{idx}", note_id=note_id)
                results[idx] = result
        return results

    @staticmethod
    def _image_ocr_fields(image_ocr: dict) -> dict:
        if not image_ocr:
            return {}
        return {
            "ocr_text": image_ocr.get("text", ""),
            "ocr_text_zh": image_ocr.get("text_zh", ""),
            "ocr_engine": image_ocr.get("engine", ""),
            "ocr_language": image_ocr.get("language", ""),
            "ocr_confidence": image_ocr.get("confidence", 0.0),
            "ocr_error": image_ocr.get("error", ""),
        }

    def _stage_local_image(self, image_path: Path, image_dir: Path, index: int) -> Path:
        job_root = (settings.outputs_dir / self.job_id).resolve()
        resolved = image_path.resolve()
        try:
            resolved.relative_to(job_root)
            return resolved
        except ValueError:
            pass

        image_dir.mkdir(parents=True, exist_ok=True)
        suffix = image_path.suffix or ".jpg"
        target = image_dir / f"local_{index:02d}{suffix}"
        if resolved != target.resolve():
            shutil.copy2(resolved, target)
        return target

    def _analyze_videos(self, subject: AuditSubject, video_dir: Path) -> list[dict]:
        results = []
        # Platform videos may already be downloaded; only uploads use this profile.
        video_limits = (
            {"max_frames": 64, "ocr_max_frames": 32, "sheet_frames": 16,
             "review_model": UPLOAD_VIDEO_REVIEW_MODEL, "review_image_max_side": 1440}
            if subject.platform == "local" else {}
        )
        local_videos = [Path(path) for path in subject.local_video_paths if Path(path).exists()]
        for idx, local in enumerate(local_videos[:1]):
            job_store.log(self.job_id, f"笔记 {subject.note_id}：使用本地视频 {local}")
            results.append(self._analyze_video_file(
                index=idx,
                video_path=local,
                video_dir=video_dir,
                url="",
                source="local",
                title=subject.title,
                desc=subject.desc,
                **video_limits,
            ))

        if results:
            return results

        if subject.video_urls:
            job_store.log(
                self.job_id,
                f"笔记 {subject.note_id}：本地未找到视频文件，将尝试远程下载。"
                f"期望目录：crawler/{PLATFORM_DATA_DIRS.get(subject.platform, subject.platform)}/videos/{subject.note_id} "
                f"或 assets/{subject.note_id}/videos",
            )

        for idx, url in enumerate(subject.video_urls[:1]):
            job_store.log(self.job_id, f"笔记 {subject.note_id}：开始下载远程视频 {idx + 1}/1")
            target = video_dir / f"video_{idx:02d}.mp4"
            download = self._download_subject_media(subject, url, target)
            local = download.path
            if not local:
                error = download.error or "video download failed"
                job_store.log(self.job_id, f"笔记 {subject.note_id}：视频下载失败：{error}")
                continue

            if not self._is_probably_video_file(local):
                job_store.log(self.job_id, f"笔记 {subject.note_id}：远程媒体不是可播放视频，已跳过 {local.name}")
                try:
                    local.unlink()
                except OSError:
                    pass
                continue

            results.append(self._analyze_video_file(
                index=idx,
                video_path=local,
                video_dir=video_dir,
                url=url,
                source="download",
                title=subject.title,
                desc=subject.desc,
                **video_limits,
            ))
        return results

    def _analyze_video_file(
        self,
        index: int,
        video_path: Path,
        video_dir: Path,
        url: str,
        source: str,
        title: str = "",
        desc: str = "",
        *,
        max_frames: int | None = None,
        ocr_max_frames: int | None = None,
        sheet_frames: int | None = None,
        review_model: str | None = None,
        review_image_max_side: int | None = None,
    ) -> dict:
        review_model = review_model or settings.qwen_contact_sheet_model
        max_frames = settings.video_review_max_frames if max_frames is None else max_frames
        ocr_max_frames = settings.video_ocr_max_frames if ocr_max_frames is None else ocr_max_frames
        authoritative_m3 = bool(getattr(self, "authoritative_m3", False))
        started_at = perf_counter()
        video_label = f"视频 {index + 1}"
        job_store.log(self.job_id, f"{video_label}：开始处理 {video_path}")
        transcript = {"text": "", "segments": []}
        timeline_frames: list[dict] = []
        moment_sheets: list[dict] = []
        moments: list[dict] = []
        precise_sheets: list[dict] = []
        ocr_track = {
            "states": [],
            "metrics": {
                "enabled": settings.ocr_enabled,
                "mode": "timeline_frame",
                "max_frames": ocr_max_frames,
                "ocr_calls": 0,
                "translation_calls": 0,
                "errors": 0,
            },
        }
        errors = []

        audio_phase = "audio_extraction"
        try:
            job_store.log(self.job_id, f"{video_label}：开始抽取音频")
            audio_path = self.audio.extract_audio(video_path, video_dir / f"audio_{index:02d}")
            if audio_path:
                audio_phase = "asr"
                job_store.log(self.job_id, f"{video_label}：音频抽取完成，开始 ASR 转写")
                if authoritative_m3:
                    self._validate_authoritative_asr_configuration()
                try:
                    transcript = self.audio.transcribe(audio_path)
                except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                    raise
                except Exception as exc:
                    if not authoritative_m3 or not self._asr_request_failure_code(exc):
                        raise
                    gap = self._record_audit_gap(
                        exc, stage="asr_transcription", label=f"{video_label}语音转写",
                        source=f"video:{index + 1}", failure_type=type(exc).__name__,
                    )
                    transcript = {"text": "", "segments": [], "completion_status": "unreviewed",
                                  "error_code": gap["error_code"]}
                else:
                    if authoritative_m3:
                        transcript = self._validated_authoritative_transcript(transcript)
                    transcript = self._translate_transcript_if_needed(
                        transcript,
                        video_label,
                    )
                    job_store.log(
                        self.job_id,
                        f"{video_label}：ASR 转写完成，engine={transcript.get('asr_engine', transcript.get('provider', 'unknown'))}，"
                        f"device={transcript.get('device', 'unknown')}，"
                        f"文本长度={len(transcript.get('text', ''))}",
                    )
                transcript = self._persist_asr_raw(
                    transcript,
                    video_dir / f"audio_{index:02d}" / "asr_raw.json",
                    settings.outputs_dir / self.job_id,
                )
            else:
                extract_status = str(
                    getattr(self.audio, "last_extract_status", "") or ""
                )
                if authoritative_m3 and extract_status == "no_audio_track":
                    transcript = {
                        "text": "",
                        "segments": [],
                        "completion_status": "no_audio_track",
                    }
                    job_store.log(
                        self.job_id,
                        f"{video_label}：媒体已确定无音轨，跳过 ASR",
                    )
                elif authoritative_m3:
                    detail = (
                        getattr(self.audio, "last_extract_error", "")
                        or "audio extraction did not prove success"
                    )
                    raise AudioExtractionError(
                        f"audio extraction failed: {detail}"
                    )
                else:
                    detail = getattr(self.audio, "last_extract_error", "") or "audio extraction failed"
                    errors.append(f"audio extraction failed: {detail}")
                    job_store.log(self.job_id, f"{video_label}：音频抽取失败：{detail}，跳过转写")
        except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
            raise
        except Exception as exc:
            if is_content_blocked(exc) and audio_phase == "asr":
                self._record_audit_gap(exc, stage="asr_transcription", label=f"{video_label}语音转写",
                                       source=f"video:{index + 1}")
                transcript = {"text": "", "segments": [], "completion_status": "unreviewed"}
            elif audio_phase == "audio_extraction":
                diagnostic = dict(getattr(self.audio, "last_extract_diagnostic", {}) or {})
                diagnostic.setdefault("input_path", str(video_path))
                diagnostic.setdefault("last_extract_error", getattr(self.audio, "last_extract_error", "") or str(exc))
                diagnostic.setdefault("traceback", "".join(traceback.format_exception(exc)))
                failure = exc if isinstance(exc, AudioExtractionError) else AudioExtractionError(str(exc))
                failure.audio_extraction_diagnostic = diagnostic
                failure.diagnostic_paths = (
                    [diagnostic["diagnostic_path"]]
                    if diagnostic.get("diagnostic_path") and not diagnostic.get("diagnostic_write_error") else []
                )
                failure.diagnostic_write_errors = (
                    [diagnostic["diagnostic_write_error"]]
                    if diagnostic.get("diagnostic_write_error") else []
                )
                job_store.log(self.job_id, f"{video_label}：音频抽取失败，详见 audio_extraction.json 或帖子失败收据")
                if authoritative_m3:
                    if failure is exc:
                        raise
                    raise failure from exc
            if authoritative_m3 and not is_content_blocked(exc):
                if isinstance(
                    exc, (AuditProviderUnavailableError, AuditProviderCallError)
                ):
                    raise
                raise AuditProviderCallError(
                    f"audio extraction or ASR failed: {exc}"
                ) from exc
            errors.append(f"audio/transcribe failed: {exc}")
            job_store.log(self.job_id, f"{video_label}：音频/转写失败：{exc}")

        try:
            job_store.log(
                self.job_id,
                f"{video_label}：开始抽取 timeline frames，最多 {max_frames} 帧，"
                f"scene={settings.video_scene_threshold}，fps-floor={settings.video_fps_floor_seconds}s",
            )
            frame_infos = self.frames.extract_timeline_frames(
                video_path=video_path,
                output_dir=video_dir / f"frames_{index:02d}",
                max_frames=max_frames,
            )
            job_store.log(self.job_id, f"{video_label}：timeline frames 抽取完成，共 {len(frame_infos)} 帧")
            ocr_started = perf_counter()
            frame_ocr_results = self._scan_timeline_ocr_batch(
                index, video_label, frame_infos, max_frames=ocr_max_frames,
            )
            for frame_idx, frame in enumerate(frame_infos, start=1):
                frame_ts = float(frame.get("timestamp") or 0.0)
                frame_ocr = frame_ocr_results.get(frame_idx) or {}
                if frame_ocr:
                    self._update_ocr_metrics(ocr_track, frame_ocr)
                external_ocr = self._frame_ocr_as_external_ocr(frame_ocr, frame_ts)
                enriched = {
                    **frame,
                    "asset_rel": self._to_job_rel(frame.get("path"), settings.outputs_dir / self.job_id),
                    "external_ocr": external_ocr,
                    "ocr_alignment_status": "timeline_frame" if external_ocr else "none",
                    "ocr_text": frame_ocr.get("text", ""),
                    "ocr_text_zh": frame_ocr.get("text_zh", ""),
                    "ocr_engine": frame_ocr.get("engine", ""),
                    "ocr_language": frame_ocr.get("language", ""),
                    "ocr_error": frame_ocr.get("error", ""),
                    "ocr_confidence": frame_ocr.get("confidence", 0.0),
                    "video_index": index,
                    "frame_index": frame_idx,
                }
                timeline_frames.append(enriched)
                if external_ocr:
                    ocr_track["states"].extend(external_ocr)
            metrics = ocr_track.get("metrics") or {}
            metrics["candidate_frames"] = len(frame_infos)
            metrics["sampled_frames"] = len(frame_ocr_results)
            metrics["skipped_frames"] = max(0, len(frame_infos) - len(frame_ocr_results))
            job_store.log(
                self.job_id,
                f"{video_label}：timeline OCR 完成，sampled={metrics.get('sampled_frames', 0)}/{metrics.get('candidate_frames', 0)}，"
                f"ocr_calls={metrics.get('ocr_calls', 0)}，"
                f"translation_calls={metrics.get('translation_calls', 0)}，errors={metrics.get('errors', 0)}，"
                f"耗时={perf_counter() - ocr_started:.1f}s",
            )

            _, _, duration = self.frames.video_meta(video_path)
            sheet_size = max(1, settings.video_review_sheet_frames if sheet_frames is None else sheet_frames)
            chunks = [
                timeline_frames[start:start + sheet_size]
                for start in range(0, len(timeline_frames), sheet_size)
            ]
            duration = max(duration, max((float(frame.get("timestamp") or 0.0) for frame in timeline_frames), default=0.0))
            review_jobs: list[dict] = []
            review_sheets_created: list[dict] = []
            frames_by_segment: dict[str, list[dict]] = {}
            library_policies = self._active_library_policies(["vision", "ocr", "asr"])
            for segment_idx, chunk in enumerate(chunks, start=1):
                segment_id = f"video:{index + 1}/segment:{segment_idx}"
                sheet_path = video_dir / f"review_sheets_{index:02d}" / f"segment_{segment_idx:02d}.jpg"
                self.frames.create_contact_sheet(chunk, sheet_path, columns=4, rows=4)
                has_next_segment = segment_idx < len(chunks)
                main_start = (
                    float(chunks[segment_idx - 2][-1].get("timestamp") or 0.0)
                    if segment_idx > 1 else 0.0
                )
                main_end = float(chunk[-1].get("timestamp") or 0.0) if has_next_segment else duration
                boundary_ts = main_end if has_next_segment else main_start
                overlap = max(0.0, settings.video_review_asr_overlap_seconds)
                asr_start = max(0.0, main_start - (overlap if segment_idx > 1 else 0.0))
                asr_end = min(duration, main_end + (overlap if has_next_segment else 0.0))
                ocr_chunks = self._build_ocr_context_chunks(chunk, segment_id)
                asr_chunks = self._build_asr_context_chunks(transcript, asr_start, asr_end, segment_id)
                sheet = {
                    "segment_id": segment_id,
                    "index": segment_idx,
                    "path": str(sheet_path),
                    "asset_rel": self._to_job_rel(str(sheet_path), settings.outputs_dir / self.job_id),
                    "frame_ids": [frame.get("frame_id") for frame in chunk],
                    "start": main_start,
                    "end": main_end,
                    "boundary_timestamp": boundary_ts if len(chunks) > 1 else None,
                    "ocr_chunks": ocr_chunks,
                    "asr_chunks": asr_chunks,
                    "asr_completion_status": transcript.get("completion_status", ""),
                    "library_ids": [policy.get("id") for policy in library_policies if policy.get("id")],
                }
                review_sheets_created.append(sheet)
                frames_by_segment[segment_id] = chunk
                for library_policy in library_policies:
                    prompt = self._render_review_sheet_prompt(
                        video_index=index,
                        segment=sheet,
                        frames=chunk,
                        title=title,
                        desc=desc,
                        library_policy=library_policy,
                    )
                    review_jobs.append({
                        "sheet": sheet,
                        "sheet_path": sheet_path,
                        "prompt": prompt,
                        "frames": chunk,
                        "library_policy": library_policy,
                        "review_model": review_model,
                        "review_image_max_side": review_image_max_side,
                    })

            workers = max(1, min(settings.video_review_concurrency, len(review_jobs) or 1))
            if review_jobs:
                job_store.log(
                    self.job_id,
                    f"{video_label}：开始按库 Sheet 审核，并发={workers}，"
                    f"sheet={len(review_sheets_created)}，风险库={len(library_policies)}，任务={len(review_jobs)}",
                )

            def analyze_sheet(job: dict) -> dict:
                sheet = job["sheet"]
                segment_idx = int(sheet["index"])
                library_policy = job.get("library_policy") or {}
                library_label = library_policy.get("title") or library_policy.get("id") or "默认风险库"
                mode = "remote_vlm" if settings.use_remote_vlm else ("dashscope_api" if self.qwen.enabled else "mock")
                job_store.log(self.job_id, f"{video_label}：Sheet {segment_idx} · {library_label} 审核开始，mode={mode}")
                vlm_started = perf_counter()
                try:
                    analysis = self._audit_review_sheet(job, authoritative_m3=authoritative_m3)
                except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                    raise
                except Exception as exc:
                    gap = self._record_audit_gap(
                        exc, stage="video_segment_audit", label=f"{video_label}第 {segment_idx} 段联合审核（画面/OCR/ASR）",
                        source=sheet["segment_id"], start=sheet.get("start"), end=sheet.get("end"),
                        risk_library_id=library_policy.get("id", ""), risk_library_label=library_label,
                    )
                    return {**job, "analysis": {"audit_status": "unreviewed", "audit_gap": gap}}
                job_store.log(
                    self.job_id,
                    f"{video_label}：Sheet {segment_idx} · {library_label} 审核完成，"
                    f"score={analysis.get('segment_score')}，risks="
                    f"{sum(len(analysis.get(key) or []) for key in ('visual_risks', 'ocr_risks', 'asr_risks'))}，"
                    f"耗时={perf_counter() - vlm_started:.1f}s",
                )
                return {**job, "analysis": analysis}

            if workers <= 1 or len(review_jobs) <= 1:
                analyzed_sheets = [analyze_sheet(job) for job in review_jobs]
            else:
                analyzed_sheets = []
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    futures = {executor.submit(analyze_sheet, job): job for job in review_jobs}
                    for future in as_completed(futures):
                        analyzed_sheets.append(future.result())

            moment_sheets.extend(review_sheets_created)
            reviewed_by_segment: dict[str, list[dict]] = {}
            for reviewed in analyzed_sheets:
                segment_id = str((reviewed.get("sheet") or {}).get("segment_id") or "")
                if segment_id:
                    reviewed_by_segment.setdefault(segment_id, []).append(reviewed)
            for sheet in review_sheets_created:
                segment_id = str(sheet.get("segment_id") or "")
                reviewed_items = sorted(
                    reviewed_by_segment.get(segment_id) or [],
                    key=lambda item: str((item.get("library_policy") or {}).get("id") or ""),
                )
                analyses = [item.get("analysis") or {} for item in reviewed_items]
                merged_analysis = self._merge_segment_reviews(analyses)
                chunk = frames_by_segment.get(segment_id) or []
                moments.append({
                    **sheet,
                    "analysis": merged_analysis,
                    "library_reviews": [
                        {
                            "audit_status": analysis.get("audit_status", "completed"),
                            "risk_library_id": analysis.get("risk_library_id", ""),
                            "risk_library_label": analysis.get("risk_library_label", ""),
                            "segment_score": analysis.get("segment_score"),
                            "segment_level": analysis.get("segment_level", "unknown"),
                            "segment_summary": analysis.get("segment_summary", ""),
                            **(
                                {
                                    "matched_exemption_ids": analysis.get(
                                        "matched_exemption_ids"
                                    )
                                    or []
                                }
                                if self._is_ruleset_v2()
                                else {}
                            ),
                        }
                        for analysis in analyses
                    ],
                    "frames": [
                        {
                            "frame_id": frame.get("frame_id"),
                            "timestamp": frame.get("timestamp"),
                            "frame_number": frame.get("frame_number"),
                            "asset_rel": frame.get("asset_rel"),
                            "ocr_text": frame.get("ocr_text", ""),
                            "ocr_text_zh": frame.get("ocr_text_zh", ""),
                        }
                        for frame in chunk
                    ],
                })

        except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
            raise
        except Exception as exc:
            if authoritative_m3:
                if isinstance(exc, AuditProviderCallError):
                    raise
                raise AuditProviderCallError(
                    f"visual Provider or frame analysis failed: {exc}"
                ) from exc
            errors.append(f"frame analysis failed: {exc}")
            job_store.log(self.job_id, f"{video_label}：视频画面分析失败：{exc}")

        elapsed = perf_counter() - started_at
        job_store.log(self.job_id, f"{video_label}：处理完成，耗时 {elapsed:.1f}s")

        result = {
            "index": index,
            "url": url,
            "local_path": str(video_path),
            "source": source,
            "transcript": transcript,
            "ocr_track": ocr_track,
            "ocr_metrics": ocr_track.get("metrics") or {},
            "review_model": review_model,
            "review_image_max_side": (
                settings.vl_image_max_side if review_image_max_side is None else review_image_max_side
            ),
            "timeline_frames": timeline_frames,
            "review_sheets": moment_sheets,
            "segment_reviews": moments,
            "moment_sheets": [],
            "moments": [],
            "precise_sheets": [],
            "frames": timeline_frames,
            "duration": duration if 'duration' in locals() else 0.0,
        }

        curve_png = video_dir / f"frames_{index:02d}" / "keyframe_curve.png"
        curve_json = video_dir / f"frames_{index:02d}" / "keyframe_curve.json"
        if curve_png.exists():
            job_root = settings.outputs_dir / self.job_id
            result["keyframe_curve_path"] = str(curve_png)
            result["selected_frame_count"] = len(timeline_frames)
            try:
                result["keyframe_curve_rel"] = curve_png.relative_to(job_root).as_posix()
                if curve_json.exists():
                    result["keyframe_curve_json_rel"] = curve_json.relative_to(job_root).as_posix()
            except ValueError:
                pass

        if errors:
            result["errors"] = errors
        return result

    def _scan_timeline_ocr_batch(
        self, video_index: int, video_label: str, frame_infos: list[dict], *, max_frames: int | None = None,
    ) -> dict[int, dict]:
        if not frame_infos:
            return {}
        max_frames = settings.video_ocr_max_frames if max_frames is None else max_frames
        ocr_frames = self._select_timeline_ocr_frames(frame_infos, max_frames)
        if len(ocr_frames) < len(frame_infos):
            job_store.log(
                self.job_id,
                f"{video_label}：OCR timeline frames sampled {len(ocr_frames)}/{len(frame_infos)}",
            )
        workers = max(1, settings.ocr_concurrency) if settings.ocr_enabled else 1

        def scan(sample_idx: int, frame_idx: int, frame: dict) -> tuple[int, dict]:
            job_store.log(
                self.job_id,
                f"{video_label}：OCR timeline frame {sample_idx}/{len(ocr_frames)} "
                f"(source {frame_idx}/{len(frame_infos)})",
            )
            frame_ts = float(frame.get("timestamp") or 0.0)
            try:
                result = self.ocr.scan_image(
                    Path(frame["path"]),
                    timestamp=frame_ts,
                    frame_num=frame.get("frame_number"),
                    state_id=f"video_{video_index + 1}_frame_{frame_idx:04d}",
                    log=lambda message: job_store.log(self.job_id, f"{video_label}：{message}"),
                )
            except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                raise
            except Exception as exc:
                if not is_content_blocked(exc):
                    raise
                result = {"error_code": "audit_content_blocked", "text": "", "text_zh": ""}
            if result.get("error_code") == "audit_content_blocked":
                self._record_audit_gap(QwenContentBlockedError(), stage="ocr_extraction",
                                       label=f"{video_label} OCR 识别", source=f"video:{video_index + 1}",
                                       start=frame.get("timestamp"), end=frame.get("timestamp"), frame_id=frame.get("frame_id"))
            return frame_idx, result

        if workers <= 1 or len(ocr_frames) <= 1:
            return dict(
                scan(sample_idx, frame_idx, frame)
                for sample_idx, (frame_idx, frame) in enumerate(ocr_frames, start=1)
            )

        results: dict[int, dict] = {}
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_map = {
                executor.submit(scan, sample_idx, frame_idx, frame): frame_idx
                for sample_idx, (frame_idx, frame) in enumerate(ocr_frames, start=1)
            }
            for future in as_completed(future_map):
                idx = future_map[future]
                try:
                    frame_idx, result = future.result()
                except (AnalysisPersistenceError, InvestigationCreationError, RecoveryWaitExhausted, InterruptedError):
                    raise
                except Exception as exc:
                    results[idx] = {
                        "text": "",
                        "text_zh": "",
                        "translation": {},
                        "confidence": 0.0,
                        "engine": settings.ocr_engine,
                        "language_hint": settings.ocr_language_hint,
                        "error": str(exc),
                        "enabled": settings.ocr_enabled,
                    }
                else:
                    results[frame_idx] = result
        return results

    @staticmethod
    def _select_timeline_ocr_frames(frame_infos: list[dict], max_frames: int) -> list[tuple[int, dict]]:
        indexed = list(enumerate(frame_infos, start=1))
        if max_frames <= 0 or len(indexed) <= max_frames:
            return indexed
        if max_frames == 1:
            return [indexed[len(indexed) // 2]]

        last_index = len(indexed) - 1
        positions: list[int] = []
        seen: set[int] = set()
        for sample_idx in range(max_frames):
            position = round(sample_idx * last_index / (max_frames - 1))
            if position not in seen:
                positions.append(position)
                seen.add(position)

        if len(positions) < max_frames:
            for position in range(len(indexed)):
                if position in seen:
                    continue
                positions.append(position)
                seen.add(position)
                if len(positions) >= max_frames:
                    break
            positions.sort()

        return [indexed[position] for position in positions[:max_frames]]

    @staticmethod
    def _update_ocr_metrics(ocr_track: dict, frame_ocr: dict) -> None:
        metrics = ocr_track.get("metrics") or {}
        ocr_track["metrics"] = metrics
        if frame_ocr.get("enabled", settings.ocr_enabled):
            metrics["ocr_calls"] = int(metrics.get("ocr_calls") or 0) + 1
        if frame_ocr.get("translation"):
            metrics["translation_calls"] = int(metrics.get("translation_calls") or 0) + 1
        if frame_ocr.get("error"):
            metrics["errors"] = int(metrics.get("errors") or 0) + 1

    def _build_ocr_context_chunks(self, frames: list[dict], segment_id: str) -> list[dict]:
        if not frames:
            return []
        group_count = max(1, (len(frames) + 4) // 5)
        base_size, remainder = divmod(len(frames), group_count)
        sizes = [base_size + (1 if idx < remainder else 0) for idx in range(group_count)]
        chunks: list[dict] = []
        offset = 0
        for chunk_index, size in enumerate(sizes, start=1):
            chunk_frames = frames[offset : offset + size]
            offset += size
            items: list[dict] = []
            for frame in chunk_frames:
                frame_id = str(frame.get("frame_id") or "")
                source_text = self._truncate_text(frame.get("ocr_text", ""), settings.fusion_ocr_text_max_chars)
                translation_zh = self._truncate_text(frame.get("ocr_text_zh", ""), settings.fusion_ocr_text_max_chars)
                timestamp = round(float(frame.get("timestamp") or 0.0), 3)
                duplicate_key = (" ".join(source_text.split()), " ".join(translation_zh.split()))
                previous = items[-1] if items else None
                if previous and duplicate_key != ("", "") and duplicate_key == previous.get("duplicate_key"):
                    previous["frame_ids"].append(frame_id)
                    previous["end"] = timestamp
                    continue
                items.append({
                    "frame_ids": [frame_id],
                    "start": timestamp,
                    "end": timestamp,
                    "source_text": source_text,
                    "translation_zh": translation_zh,
                    "duplicate_key": duplicate_key,
                })
            for item in items:
                item.pop("duplicate_key", None)
            chunks.append({
                "ocr_chunk_id": f"{segment_id}/ocr:{chunk_index}",
                "frame_ids": [str(frame.get("frame_id") or "") for frame in chunk_frames],
                "start": round(float(chunk_frames[0].get("timestamp") or 0.0), 3),
                "end": round(float(chunk_frames[-1].get("timestamp") or 0.0), 3),
                "items": items,
            })
        return chunks

    def _build_asr_context_chunks(
        self,
        transcript: dict,
        start_ts: float,
        end_ts: float,
        segment_id: str,
    ) -> list[dict]:
        source_segments: list[dict] = []
        for source_index, seg in enumerate(transcript.get("segments") or [], start=1):
            try:
                start = float(seg.get("start") or 0.0)
                end = float(seg.get("end") if seg.get("end") is not None else start)
            except (TypeError, ValueError):
                continue
            if end < start_ts or start > end_ts:
                continue
            dolphin_text = self._truncate_text(seg.get("source_text_dolphin") or seg.get("text", ""), 500)
            mms_text = self._truncate_text(seg.get("source_text_mms", ""), 500)
            translation_zh = self._truncate_text(seg.get("translation_zh", ""), 600)
            if not dolphin_text and not mms_text and not translation_zh:
                continue
            source_segments.append({
                "source_segment_id": f"asr_raw:{source_index}",
                "start": start,
                "end": max(start, end),
                "source_text_dolphin": dolphin_text,
                "source_text_mms": mms_text,
                "translation_zh": translation_zh,
                "consistency": self._truncate_text(
                    seg.get("translation_notes") or seg.get("translation_confidence") or "",
                    100,
                ),
            })

        if not source_segments and not transcript.get("segments"):
            fallback_text = self._truncate_text(transcript.get("text", ""), 1000)
            fallback_zh = self._truncate_text(transcript.get("text_zh", ""), 1200)
            if not fallback_text and not fallback_zh:
                return []
            source_segments = [{
                "source_segment_id": "asr_raw:1",
                "start": start_ts,
                "end": end_ts,
                "source_text_dolphin": fallback_text,
                "source_text_mms": self._truncate_text((transcript.get("mms") or {}).get("text", ""), 1000),
                "translation_zh": fallback_zh,
                "consistency": self._truncate_text((transcript.get("translation") or {}).get("asr_consistency", ""), 100),
            }]
        if not source_segments:
            return []

        total_chars = sum(
            len(item["source_text_dolphin"]) + len(item["translation_zh"])
            for item in source_segments
        )
        configured_max = max(1, min(4, settings.video_review_asr_chunks))
        target_count = 1
        for threshold in (180, 500, 900):
            if total_chars > threshold:
                target_count += 1
        target_count = min(configured_max, target_count, len(source_segments))
        groups = self._partition_weighted_segments(source_segments, target_count)
        global_consistency = self._truncate_text(
            (transcript.get("translation") or {}).get("asr_consistency", ""),
            120,
        )
        chunks: list[dict] = []
        for chunk_index, group in enumerate(groups, start=1):
            chunks.append({
                "asr_chunk_id": f"{segment_id}/asr:{chunk_index}",
                "start": round(float(group[0]["start"]), 3),
                "end": round(float(group[-1]["end"]), 3),
                "source_segment_ids": [item["source_segment_id"] for item in group],
                "source_text_dolphin": " ".join(item["source_text_dolphin"] for item in group if item["source_text_dolphin"]),
                "source_text_mms": " ".join(item["source_text_mms"] for item in group if item["source_text_mms"]),
                "translation_zh": " ".join(item["translation_zh"] for item in group if item["translation_zh"]),
                "consistency": global_consistency or "；".join(
                    dict.fromkeys(item["consistency"] for item in group if item["consistency"])
                ),
            })
        return chunks

    @staticmethod
    def _partition_weighted_segments(segments: list[dict], group_count: int) -> list[list[dict]]:
        if group_count <= 1 or len(segments) <= 1:
            return [segments]
        weights = [
            max(1, len(item.get("source_text_dolphin", "")) + len(item.get("translation_zh", "")))
            for item in segments
        ]
        groups: list[list[dict]] = []
        offset = 0
        remaining_weight = sum(weights)
        for group_index in range(group_count):
            remaining_groups = group_count - group_index
            max_take = len(segments) - offset - (remaining_groups - 1)
            if remaining_groups == 1:
                take = max_take
            else:
                target = remaining_weight / remaining_groups
                take = 1
                accumulated = weights[offset]
                while take < max_take:
                    next_weight = weights[offset + take]
                    if abs(accumulated - target) <= abs(accumulated + next_weight - target):
                        break
                    accumulated += next_weight
                    take += 1
            group = segments[offset : offset + take]
            groups.append(group)
            consumed = sum(weights[offset : offset + take])
            offset += take
            remaining_weight -= consumed
        return groups

    def _render_review_sheet_prompt(
        self,
        *,
        video_index: int,
        segment: dict,
        frames: list[dict],
        title: str,
        desc: str,
        library_policy: dict | None = None,
    ) -> str:
        library_policy = library_policy if isinstance(library_policy, dict) else {}
        payload = {
            "video": video_index + 1,
            "segment_id": segment.get("segment_id"),
            "main_time_range": {"start": segment.get("start"), "end": segment.get("end")},
            "risk_library": library_policy,
            "title": self._truncate_text(title, 180),
            "desc": self._truncate_text(desc, 360),
            "frames": [
                {
                    "frame_id": frame.get("frame_id"),
                    "frame_number": frame.get("frame_number"),
                    "timestamp": round(float(frame.get("timestamp") or 0.0), 3),
                }
                for frame in frames
            ],
            "ocr_chunks": segment.get("ocr_chunks") or [],
            "asr_chunks": segment.get("asr_chunks") or [],
        }
        if segment.get("asr_completion_status") == "unreviewed":
            payload["asr_completion_status"] = "unreviewed"
            payload["coverage_instruction"] = (
                "语音未审，不代表没有语音或语音无风险。只审核可用画面、OCR 与帖子上下文，"
                "不得根据画面猜测语音，不得生成 ASR 风险证据；asr_risks 必须为空。"
                "在 segment_summary 说明语音未审，结论仅覆盖已审核内容。"
            )
        if self._is_ruleset_v2():
            return self._render_v2_json_prompt(
                self.prompt_set.frame_prompt,
                payload,
                limit=settings.frame_audit_prompt_max_chars,
                kind="frame",
            )
        return (
            "你是视频内容审核器。输入图片是一张按真实时间排序的 4x4 contact sheet；空白格不代表视频内容。"
            "请只按输入 JSON 中 risk_library 指定的风险库审核本分段，并结合帖子上下文、逐帧 OCR 原文/中文译文和对应时间范围内的 ASR 大段。\n"
            "只输出合法 JSON，不要输出 Markdown，不要复述 OCR 或 ASR 全文：\n"
            "{\n"
            '  "segment_summary": "客观概括，最多45个汉字",\n'
            '  "segment_score": 0,\n'
            '  "risk_library_id": "风险库 id",\n'
            '  "risk_library_label": "风险库名称",\n'
            '  "visual_risks": [{"frame_ids":["f0001"],"score":0,"risk_type":"类别","reason":"短原因"}],\n'
            '  "ocr_risks": [{"ocr_chunk_id":".../ocr:1","frame_ids":["f0001"],"score":0,"risk_type":"类别","reason":"短原因"}],\n'
            '  "asr_risks": [{"asr_chunk_id":".../asr:1","score":0,"risk_type":"类别","reason":"短原因"}]\n'
            "}\n"
            "约束：所有 ID 只能从输入 JSON 中选择；没有明确风险时对应数组为空。"
            "每条风险的 score 为 0-100，reason 最多 35 个汉字。"
            "必须区分宣扬、诱导、攻击、交易、组织和新闻、科普、批判、举报、反讽、正常生活等豁免语境；不要仅凭关键词判违规。\n"
            + "输入 JSON：\n"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )

    def _video_rule_code_mapping(self) -> dict[str, str]:
        """Bind short codes to the ordered, frozen rules of this request."""
        routes = self.rule_snapshot.get("stage_routes") or {}
        rule_ids = list(dict.fromkeys(routes.get("video_frame_evidence") or []))
        return {f"R{index:02d}": rule_id for index, rule_id in enumerate(rule_ids, start=1)}

    @staticmethod
    def _decode_video_rule_codes(raw: dict, mapping: dict[str, str]) -> dict:
        decoded = dict(raw)
        for field in ("visual_risks", "ocr_risks", "asr_risks"):
            decoded[field] = []
            for original in raw.get(field) or []:
                item = dict(original)
                code = str(item.get("rule_id") or item.get("id") or "").strip()
                if code:
                    if code not in mapping:
                        raise FusionAuditContractError(f"video_frame_evidence has an unknown rule code: {code!r}")
                    item["rule_id"] = mapping[code]
                    if "id" in item:
                        item["id"] = mapping[code]
                # Missing codes on non-none items still fail native validation.
                decoded[field].append(item)
        return decoded

    def _audit_review_sheet(self, job: dict, *, authoritative_m3: bool) -> dict:
        """Select short rule codes, restore stable IDs, and correct at most once."""
        sheet = job["sheet"]
        review_model = job.get("review_model") or settings.qwen_contact_sheet_model
        image_options = (
            {"image_max_side": job["review_image_max_side"]}
            if job.get("review_image_max_side") is not None else {}
        )
        is_v2 = self._is_ruleset_v2()
        mapping = self._video_rule_code_mapping() if is_v2 else {}
        base_prompt = job["prompt"]
        if mapping:
            reverse = {value: key for key, value in mapping.items()}
            # One substitution pass prevents overlapping rule names or codes
            # from changing the mapping. Business rule descriptions stay intact.
            pattern = r"(?<![A-Za-z0-9_.:-])(?:" + "|".join(re.escape(value) for value in sorted(reverse, key=len, reverse=True)) + r")(?![A-Za-z0-9_.:-])"
            base_prompt = re.sub(pattern, lambda match: reverse[match.group()], base_prompt)
            base_prompt = base_prompt.replace("stable rule_id", "本次短编号，例如R01")
        if is_v2:
            # Frozen profiles may still contain the legacy zero-score item example.
            # Clarify wire format without changing frozen rules or accepting blanks.
            base_prompt += '\n视频无风险输出协议 video-empty-risks-v1：此前结构示例中的零分对象不是要填写的风险。visual_risks、ocr_risks、asr_risks 仅放明确风险；正常内容和无风险说明写入 segment_summary，相应数组返回 []。不得输出 score=0 的无风险占位项或空 risk_level。真实风险项使用有效规则编号及一致的 low=40、medium=60、high=80。无风险示例：{"segment_summary":"正常技术介绍，未发现明确风险","segment_score":0,"visual_risks":[],"ocr_risks":[],"asr_risks":[]}\n'
            base_prompt += "\n规则编号协议 video-rule-codes-v1：每个风险项的 rule_id 只能从下列短编号中准确选择，禁止自造、拼接、猜测或输出完整规则ID。必须满足该编号对应规则的必要条件；编号正确不代表风险成立，无明确风险时对应数组为空。frame_id、ocr_chunk_id、asr_chunk_id、豁免ID不是规则编号，保持原格式。\n" + json.dumps({"allowed_rule_codes": list(mapping)}, ensure_ascii=False)
        prompt = base_prompt
        attempts = 2 if is_v2 else 1
        allowed = {
            "rule_codes": list(mapping),
            "frame_ids": [item["frame_id"] for item in job["frames"]],
            "ocr_chunk_ids": [item["ocr_chunk_id"] for item in sheet.get("ocr_chunks") or []],
            "asr_chunk_ids": [item["asr_chunk_id"] for item in sheet.get("asr_chunks") or []],
        }
        diagnostic_paths: list[str] = []
        write_errors: list[dict] = []
        for attempt in range(1, attempts + 1):
            trace_id = str(time_ns())
            raw = None
            phase = "provider_call"
            trace = {
                "protocol": "video-rule-codes-v1", "attempt": attempt,
                "segment_id": sheet.get("segment_id"), "rule_code_mapping": mapping,
                "request_prompt": prompt, "sheet": sheet, "frames": job["frames"],
                "model": review_model, "max_tokens": settings.fusion_max_tokens,
                "image_max_side": image_options.get("image_max_side", settings.vl_image_max_side),
                "allowed_ids": allowed, "status": "requesting",
            }
            trace_path = settings.outputs_dir / self.job_id / "video_review_requests" / f"{trace_id}-{attempt}.json"
            label = f"视频分段 {sheet.get('segment_id')}："
            self._save_audit_trace(trace_path, trace, diagnostic_paths, write_errors, label=label)
            try:
                raw = self.qwen.analyze_image(
                    job["sheet_path"], prompt,
                    max_tokens=settings.fusion_max_tokens,
                    model=review_model,
                    **image_options,
                )
                trace.update(parsed_response=raw, raw_provider_response=self._image_raw_response(),
                             status="response_received")
                # Persist before validation or normalization can fail.
                self._save_audit_trace(trace_path, trace, diagnostic_paths, write_errors, label=label)
                phase = "contract_validation"
                validated = (
                    self._validated_authoritative_visual_response(
                        raw,
                        response_contract="video_segment",
                        backend_library_identity=(
                            job.get("library_policy") or {}
                            if is_v2
                            else None
                        ),
                    )
                    if authoritative_m3
                    else raw
                )
                phase = "rule_code_decoding"
                decoded = self._decode_video_rule_codes(validated, mapping) if is_v2 else validated
                phase = "normalization"
                analysis = self._normalize_segment_review(
                    decoded, sheet, job["frames"], library_policy=job.get("library_policy") or {},
                )
            except Exception as exc:
                chain = []
                cause = exc
                while cause is not None and id(cause) not in {id(error) for error in chain}:
                    chain.append(cause)
                    cause = cause.__cause__ or cause.__context__
                contract_error = (
                    phase != "provider_call"
                    and isinstance(exc, (FusionAuditContractError, AuditProviderCallError))
                    and not is_content_blocked(exc)
                )
                retry = bool(is_v2 and contract_error and attempt < attempts)
                returned = [
                    str(item.get("rule_id") or item.get("id") or "")
                    for field in ("visual_risks", "ocr_risks", "asr_risks")
                    for values in [raw.get(field)] if isinstance(values, list)
                    for item in values if isinstance(item, dict)
                ] if isinstance(raw, dict) else []
                trace.update(
                    status="contract_invalid" if contract_error else "failed",
                    phase=phase, error=str(exc) if contract_error else type(exc).__name__,
                    error_type=type(exc).__name__, cause_types=[type(error).__name__ for error in chain],
                    # Never include exception messages, source text or locals here:
                    # transport failures may embed request credentials.
                    exception_chain=[{
                        "error_type": type(error).__name__,
                        "stack_frames": [{"file": frame.filename, "line": frame.lineno,
                                          "function": frame.name}
                                         for frame in traceback.extract_tb(error.__traceback__)],
                    } for error in chain],
                    will_retry=retry, returned_rule_codes=returned,
                    parsed_response=raw, raw_provider_response=self._image_raw_response(),
                )
                self._save_audit_trace(trace_path, trace, diagnostic_paths, write_errors, label=label)
                directory = settings.outputs_dir / self.job_id / "video_review_failures" / f"{trace_id}-{attempt}"
                saved = self._save_audit_trace(
                    directory / "failure.json", trace, diagnostic_paths, write_errors, label=label
                )
                # Preserve the existing failure-sheet artifact; copying cannot
                # replace the original model/validation exception.
                if saved:
                    image_path = Path(job["sheet_path"])
                    copy_path = directory / ("sheet" + image_path.suffix)
                    try:
                        with image_path.open("rb") as source, os.fdopen(
                            os.open(copy_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                        ) as target:
                            shutil.copyfileobj(source, target)
                    except Exception as copy_error:
                        write_errors.append({"path": str(copy_path), "error_type": type(copy_error).__name__})
                exc.diagnostic_paths = list(diagnostic_paths)
                exc.diagnostic_write_errors = list(write_errors)
                try:
                    job_store.log(self.job_id,
                                  f"{label}审核失败 {attempt}/{attempts}，phase={phase}，"
                                  f"error_type={type(exc).__name__}，已保存诊断={bool(saved)}")
                except Exception:
                    pass
                if not retry:
                    raise
                correction = "请按具体错误纠正输出结构或规则、证据引用。"
                if "risk_level" in str(exc):
                    correction = (
                        "本次错误是 risk_level 缺失或非法，不只是规则编号错误。"
                        "重新核对原证据：无风险说明移到 segment_summary，相应风险数组留空；"
                        "确有风险则填写有效规则编号、low|medium|high 等级及一致的 40|60|80 分数。"
                        "不得仅为通过校验把空等级猜填为 none 或其他等级。"
                    )
                prompt = base_prompt + "\n上次输出未通过程序校验。" + correction + "沿用原审核标准，不得为了通过校验删除真实风险；可以移除误填的零分无风险占位项。只输出 JSON。\n" + json.dumps({
                    "error": str(exc), "returned_rule_codes": returned, "allowed_ids": allowed,
                }, ensure_ascii=False)
                continue
            trace.update(status="validated", normalized_analysis=analysis)
            self._save_audit_trace(trace_path, trace, diagnostic_paths, write_errors, label=label)
            return analysis
        raise AssertionError("video review attempts exhausted without a result")

    def _normalize_segment_review(
        self,
        analysis: dict,
        sheet: dict,
        frames: list[dict],
        *,
        library_policy: dict | None = None,
    ) -> dict:
        analysis = analysis if isinstance(analysis, dict) else {}
        library_policy = library_policy if isinstance(library_policy, dict) else {}
        risk_library_id = str(
            library_policy.get("id")
            or analysis.get("risk_library_id")
            or ""
        ).strip()
        risk_library_label = str(
            library_policy.get("title")
            or analysis.get("risk_library_label")
            or risk_library_id
        ).strip()
        valid_frame_ids = {str(frame.get("frame_id") or "") for frame in frames}
        ocr_by_id = {
            str(item.get("ocr_chunk_id") or ""): item
            for item in sheet.get("ocr_chunks") or []
        }
        asr_by_id = {
            str(item.get("asr_chunk_id") or ""): item
            for item in sheet.get("asr_chunks") or []
        }
        thresholds = self._active_thresholds()

        def normalized_score(item: dict) -> int:
            return self._normalize_risk_score(item.get("score"), item.get("risk_level") or "none")

        def is_v2_none_item(item: dict) -> bool:
            if not self._is_ruleset_v2():
                return False
            raw_score = item.get("score")
            if isinstance(raw_score, bool):
                raise FusionAuditContractError(
                    "video_frame_evidence score is missing or invalid"
                )
            try:
                score_value = float(raw_score)
            except (TypeError, ValueError) as exc:
                raise FusionAuditContractError(
                    "video_frame_evidence score is missing or invalid"
                ) from exc
            if not 0 <= score_value <= 100:
                raise FusionAuditContractError(
                    "video_frame_evidence score is outside 0-100"
                )
            if "risk_level" not in item and score_value == 0:
                return True
            if "risk_level" in item:
                return (
                    self._strict_v2_risk_level(
                        item.get("risk_level"),
                        field="video_frame_evidence.risk_level",
                        allow_none=True,
                    )
                    == "none"
                )
            return False

        applied_exemption_ids: list[str] = []

        def normalize_v2_rule(item: dict) -> tuple[str, bool]:
            if not self._is_ruleset_v2():
                return "", False
            rule_id = self._normalize_stage_rule_id(
                item.get("rule_id") or item.get("id"),
                "video_frame_evidence",
            )
            if not rule_id:
                raise FusionAuditContractError(
                    "video_frame_evidence non-none result has an invalid rule_id"
                )
            matched = self._normalize_matched_exemption_ids(
                rule_id,
                item.get("matched_exemption_ids"),
            )
            if matched:
                for exemption_id in matched:
                    if exemption_id not in applied_exemption_ids:
                        applied_exemption_ids.append(exemption_id)
            return rule_id, bool(matched)

        def normalized_level_and_score(item: dict, rule_id: str) -> tuple[str, int]:
            if not self._is_ruleset_v2():
                score = normalized_score(item)
                return self._level_from_score(score, thresholds), score
            risk_level = self._strict_v2_risk_level(
                item.get("risk_level"),
                field="video_frame_evidence.risk_level",
                allow_none=False,
            )
            return risk_level, self._risk_score_for_level(risk_level)

        visual_risks = []
        for item in analysis.get("visual_risks") or []:
            if not isinstance(item, dict):
                continue
            if is_v2_none_item(item):
                continue
            frame_ids = self._valid_reference_ids(item.get("frame_ids") or item.get("frame_id"), valid_frame_ids)
            if not frame_ids:
                if self._is_ruleset_v2():
                    raise FusionAuditContractError(
                        "video_frame_evidence visual risk has invalid frame_ids"
                    )
                continue
            rule_id, exempted = normalize_v2_rule(item)
            risk_level, score = normalized_level_and_score(item, rule_id)
            if exempted:
                continue
            normalized = {
                "frame_ids": frame_ids,
                "score": score,
                "risk_level": risk_level,
                "risk_library_id": risk_library_id,
                "risk_library_label": risk_library_label,
                "risk_type": self._normalize_risk_type(item.get("risk_type", ""), 60),
                "reason": self._truncate_text(item.get("reason", ""), 100),
            }
            if rule_id:
                normalized["rule_id"] = rule_id
            visual_risks.append(normalized)

        ocr_risks = []
        for item in analysis.get("ocr_risks") or []:
            if not isinstance(item, dict):
                continue
            if is_v2_none_item(item):
                continue
            chunk_id = str(item.get("ocr_chunk_id") or "")
            chunk = ocr_by_id.get(chunk_id)
            if not chunk:
                if self._is_ruleset_v2():
                    raise FusionAuditContractError(
                        "video_frame_evidence OCR risk has an invalid ocr_chunk_id"
                    )
                continue
            valid_chunk_frames = set(chunk.get("frame_ids") or []) & valid_frame_ids
            frame_ids = self._valid_reference_ids(item.get("frame_ids") or item.get("frame_id"), valid_chunk_frames)
            if not frame_ids:
                if self._is_ruleset_v2():
                    raise FusionAuditContractError(
                        "video_frame_evidence OCR risk has invalid frame_ids"
                    )
                continue
            rule_id, exempted = normalize_v2_rule(item)
            risk_level, score = normalized_level_and_score(item, rule_id)
            if exempted:
                continue
            normalized = {
                "ocr_chunk_id": chunk_id,
                "frame_ids": frame_ids,
                "score": score,
                "risk_level": risk_level,
                "risk_library_id": risk_library_id,
                "risk_library_label": risk_library_label,
                "risk_type": self._normalize_risk_type(item.get("risk_type", ""), 60),
                "reason": self._truncate_text(item.get("reason", ""), 100),
            }
            if rule_id:
                normalized["rule_id"] = rule_id
            ocr_risks.append(normalized)

        asr_risks = []
        for item in analysis.get("asr_risks") or []:
            if not isinstance(item, dict):
                continue
            if is_v2_none_item(item):
                continue
            chunk_id = str(item.get("asr_chunk_id") or "")
            if chunk_id not in asr_by_id:
                if self._is_ruleset_v2():
                    raise FusionAuditContractError(
                        "video_frame_evidence ASR risk has an invalid asr_chunk_id"
                    )
                continue
            rule_id, exempted = normalize_v2_rule(item)
            risk_level, score = normalized_level_and_score(item, rule_id)
            if exempted:
                continue
            normalized = {
                "asr_chunk_id": chunk_id,
                "score": score,
                "risk_level": risk_level,
                "risk_library_id": risk_library_id,
                "risk_library_label": risk_library_label,
                "risk_type": self._normalize_risk_type(item.get("risk_type", ""), 60),
                "reason": self._truncate_text(item.get("reason", ""), 100),
            }
            if rule_id:
                normalized["rule_id"] = rule_id
            asr_risks.append(normalized)

        segment_score = (
            0
            if self._is_ruleset_v2()
            else self._normalize_risk_score(analysis.get("segment_score"), "none")
        )
        segment_score = max(
            [segment_score]
            + [item["score"] for item in visual_risks + ocr_risks + asr_risks]
        )
        segment_level = (
            max(
                (item["risk_level"] for item in visual_risks + ocr_risks + asr_risks),
                key=self._risk_level_rank,
                default="none",
            )
            if self._is_ruleset_v2()
            else self._level_from_score(segment_score, thresholds)
        )
        normalized = {
            "segment_summary": self._truncate_text(analysis.get("segment_summary") or analysis.get("summary", ""), 100),
            "segment_score": segment_score,
            "segment_level": segment_level,
            "risk_library_id": risk_library_id,
            "risk_library_label": risk_library_label,
            "visual_risks": visual_risks,
            "ocr_risks": ocr_risks,
            "asr_risks": asr_risks,
        }
        if applied_exemption_ids:
            normalized["matched_exemption_ids"] = applied_exemption_ids
        return normalized

    def _merge_segment_reviews(self, analyses: list[dict]) -> dict:
        thresholds = self._active_thresholds()
        gaps = [analysis["audit_gap"] for analysis in analyses if analysis.get("audit_gap")]
        cleaned = [analysis for analysis in analyses if isinstance(analysis, dict)
                   and analysis.get("audit_status") != "unreviewed"]
        if gaps and not cleaned:
            return {"audit_status": "unreviewed", "audit_gaps": gaps,
                    "segment_score": None, "segment_level": "unknown"}
        if not cleaned:
            return {
                "segment_summary": "",
                "segment_score": 0,
                "segment_level": "none",
                "visual_risks": [],
                "ocr_risks": [],
                "asr_risks": [],
            }
        top = max(cleaned, key=lambda item: int(item.get("segment_score") or 0))
        visual_risks = []
        ocr_risks = []
        asr_risks = []
        matched_exemption_ids = []
        for analysis in cleaned:
            visual_risks.extend(analysis.get("visual_risks") or [])
            ocr_risks.extend(analysis.get("ocr_risks") or [])
            asr_risks.extend(analysis.get("asr_risks") or [])
            for exemption_id in analysis.get("matched_exemption_ids") or []:
                if exemption_id not in matched_exemption_ids:
                    matched_exemption_ids.append(exemption_id)
        segment_score = max(
            [self._normalize_risk_score(item.get("segment_score"), item.get("segment_level") or "none") for item in cleaned]
            + [int(item.get("score") or 0) for item in visual_risks + ocr_risks + asr_risks]
        )
        segment_level = (
            max(
                (item.get("risk_level", "none") for item in visual_risks + ocr_risks + asr_risks),
                key=self._risk_level_rank,
                default="none",
            )
            if self._is_ruleset_v2()
            else self._level_from_score(segment_score, thresholds)
        )
        merged = {
            "audit_status": "partial" if gaps else "completed",
            "audit_gaps": gaps,
            "segment_summary": self._truncate_text(
                top.get("segment_summary")
                or next((item.get("segment_summary") for item in cleaned if item.get("segment_summary")), ""),
                100,
            ),
            "segment_score": segment_score,
            "segment_level": segment_level,
            "visual_risks": visual_risks,
            "ocr_risks": ocr_risks,
            "asr_risks": asr_risks,
        }
        if matched_exemption_ids:
            merged["matched_exemption_ids"] = matched_exemption_ids
        return merged

    @staticmethod
    def _valid_reference_ids(values, valid_ids: set[str]) -> list[str]:
        if isinstance(values, str):
            values = [values]
        out = []
        for value in values or []:
            item = str(value or "").strip()
            if item and item in valid_ids and item not in out:
                out.append(item)
        return out

    def _render_moment_prompt(
        self,
        *,
        video_index: int,
        moment_id: str,
        frames: list[dict],
        transcript: dict,
        title: str,
        desc: str,
        start_ts: float,
        end_ts: float,
    ) -> str:
        payload = {
            "moment_id": moment_id,
            "video": video_index + 1,
            "time_range": self._time_range(start_ts, end_ts),
            "title": self._truncate_text(title, 160),
            "desc": self._truncate_text(desc, 260),
            "frames": [
                {
                    "frame_id": frame.get("frame_id"),
                    "timestamp": round(float(frame.get("timestamp") or 0.0), 2),
                    "ocr_text": self._truncate_text(frame.get("ocr_text", ""), 160),
                    "ocr_text_zh": self._truncate_text(frame.get("ocr_text_zh", ""), 160),
                }
                for frame in frames
            ],
            "asr_segments": self._segments_for_range(transcript, start_ts, end_ts, max_items=8),
        }
        return (
            "你是视频审核系统中的 Moment 粗审器。输入图片是一张 3x3 contact sheet，"
            "每个格子底部标注 frame_id 和 timestamp；最后不足 9 帧的位置为空。\n"
            "请沿用下面原关键帧审核 prompt 的判断边界，但本次只做粗审，不做最终处罚。\n\n"
            "粗审只输出合法 JSON，字段必须完全一致：\n"
            "{\n"
            '  "summary": "一句话客观概括本 contact sheet 的画面和文字主旨，最多 35 个汉字，不写审核结论",\n'
            '  "status": "safe|suspicious",\n'
            '  "candidate_frame_ids": ["只能从本次 frames 中选择，如 f0001"],\n'
            '  "risk_types": ["风险类别"],\n'
            '  "reason": "如果 suspicious，用一句话说明怀疑点；safe 时写空字符串",\n'
            '  "safe_context": "兼容字段，可留空；如需说明明显豁免语境，最多 30 个汉字"\n'
            "}\n\n"
            "约束：\n"
            "1. 只能引用本 contact sheet 中存在的 frame_id，不要输出自由时间段。\n"
            "2. 没有明确画面证据时输出 safe，candidate_frame_ids 为空数组。\n"
            "3. OCR/ASR 只是上下文线索，不要仅凭单个敏感词升级风险。\n"
            "4. summary 必须简短客观，只概括本 sheet 画面/字幕主旨，不写“安全/可疑/违规”。\n\n"
            f"原关键帧审核 prompt：\n{self.prompt_set.frame_prompt}\n\n"
            "本 Moment 上下文 JSON：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
        )

    def _render_precise_prompt(
        self,
        *,
        video_index: int,
        moment_id: str,
        candidate_frame_id: str,
        precise_frames: list[dict],
        moment_frames: list[dict],
        coarse_analysis: dict,
        transcript: dict,
    ) -> str:
        start_ts = min(float(frame.get("timestamp") or 0.0) for frame in moment_frames)
        end_ts = max(float(frame.get("timestamp") or 0.0) for frame in moment_frames)
        payload = {
            "video": video_index + 1,
            "moment_id": moment_id,
            "candidate_frame_id": candidate_frame_id,
            "coarse_reason": coarse_analysis.get("reason", ""),
            "coarse_risk_types": coarse_analysis.get("risk_types", []),
            "precise_frames": [
                {
                    "precise_frame_id": frame.get("frame_id"),
                    "timestamp": round(float(frame.get("timestamp") or 0.0), 2),
                }
                for frame in precise_frames
            ],
            "moment_ocr": self._ocr_items_for_frames(moment_frames),
            "asr_segments": self._segments_for_range(transcript, start_ts, end_ts, max_items=8),
        }
        return (
            "你是视频审核系统中的局部精审器。输入图片是一张围绕候选帧前后约 1 秒抽取的 3x3 Precise Sheet。"
            "请只复核粗审怀疑点是否有明确画面证据。\n\n"
            "请只输出合法 JSON，字段必须完全一致：\n"
            "{\n"
            '  "visual_summary": "客观概括局部连续画面",\n'
            '  "safe_context": "如果证据不足或属于正常语境，说明原因；有风险时写空字符串",\n'
            '  "risk_items": [\n'
            "    {\n"
            '      "risk_type": "风险类别",\n'
            '      "evidence": "必须引用可见画面元素或局部 OCR/ASR",\n'
            '      "reason": "为什么超出正常展示或需要复核",\n'
            '      "severity": "low|medium|high",\n'
            '      "precise_frame_id": "必须来自 precise_frames",\n'
            '      "timestamp": 0.0\n'
            "    }\n"
            "  ]\n"
            "}\n\n"
            "约束：\n"
            "1. 若没有比粗审更明确的证据，risk_items 输出空数组。\n"
            "2. 每条 risk_items 必须引用 precise_frame_id 和 timestamp。\n"
            "3. 只用相关局部 OCR/ASR 辅助判断，不要引入全量视频臆测。\n\n"
            f"原关键帧审核 prompt：\n{self.prompt_set.frame_prompt}\n\n"
            "局部精审上下文 JSON：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
        )

    def _normalize_moment_analysis(self, analysis: dict, valid_frame_ids: set[str]) -> dict:
        status = str(analysis.get("status") or "").strip().lower()
        raw_candidates = analysis.get("candidate_frame_ids") or analysis.get("candidate_frames") or []
        if isinstance(raw_candidates, str):
            raw_candidates = [raw_candidates]
        candidate_frame_ids = []
        for value in raw_candidates:
            frame_id = str(value).strip()
            if frame_id in valid_frame_ids and frame_id not in candidate_frame_ids:
                candidate_frame_ids.append(frame_id)
        risk_types = analysis.get("risk_types") or []
        if isinstance(risk_types, str):
            risk_types = [risk_types]
        risk_types = [str(item).strip() for item in risk_types if str(item).strip()]
        if status not in {"safe", "suspicious"}:
            status = "suspicious" if candidate_frame_ids or risk_types else "safe"
        if status == "safe":
            candidate_frame_ids = []
        return {
            "summary": self._truncate_text(analysis.get("summary", ""), 80),
            "status": status,
            "candidate_frame_ids": candidate_frame_ids,
            "risk_types": risk_types,
            "reason": self._truncate_text(analysis.get("reason", ""), 240),
            "safe_context": self._truncate_text(analysis.get("safe_context", ""), 240),
            "raw": analysis,
        }

    def _normalize_precise_analysis(self, analysis: dict, precise_frames: list[dict], center_frame: dict) -> dict:
        valid_by_id = {str(frame.get("frame_id")): frame for frame in precise_frames}
        center_ts = float(center_frame.get("timestamp") or 0.0)
        risk_items = []
        for item in analysis.get("risk_items") or []:
            if not isinstance(item, dict):
                continue
            rule_id = self._normalize_stage_rule_id(
                item.get("rule_id") or item.get("id"),
                "video_frame_evidence",
            )
            if self._is_ruleset_v2() and not rule_id:
                continue
            frame_id = str(item.get("precise_frame_id") or item.get("frame_id") or "").strip()
            if frame_id not in valid_by_id:
                nearest = min(
                    precise_frames,
                    key=lambda frame: abs(float(frame.get("timestamp") or 0.0) - center_ts),
                    default=None,
                )
                frame_id = str((nearest or {}).get("frame_id") or "")
            frame = valid_by_id.get(frame_id) or {}
            timestamp = item.get("timestamp")
            try:
                timestamp = float(timestamp)
            except (TypeError, ValueError):
                timestamp = float(frame.get("timestamp") or center_ts)
            risk_items.append({
                **(
                    {"rule_id": rule_id}
                    if self._is_ruleset_v2() and rule_id
                    else {}
                ),
                "risk_type": self._truncate_text(item.get("risk_type", ""), 80),
                "evidence": self._truncate_text(item.get("evidence", ""), 180),
                "reason": self._truncate_text(item.get("reason", ""), 180),
                "severity": str(item.get("severity") or "low").lower(),
                "precise_frame_id": frame_id,
                "timestamp": timestamp,
            })
        return {
            "visual_summary": self._truncate_text(analysis.get("visual_summary", ""), 260),
            "safe_context": self._truncate_text(analysis.get("safe_context", ""), 260),
            "risk_items": risk_items,
            "raw": analysis,
        }

    def _segments_for_range(self, transcript: dict, start_ts: float, end_ts: float, max_items: int = 8) -> list[dict]:
        segments = transcript.get("segments") or []
        out: list[dict] = []
        for seg in segments:
            try:
                start = float(seg.get("start") or 0.0)
                end = float(seg.get("end") if seg.get("end") is not None else start)
            except (TypeError, ValueError):
                continue
            if end < start_ts or start > end_ts:
                continue
            text = self._truncate_text(seg.get("text", ""), 220)
            text_zh = self._truncate_text(seg.get("translation_zh", ""), 260)
            if text or text_zh:
                out.append({
                    "start": start,
                    "end": end,
                    "text": text,
                    "translation_zh": text_zh,
                    "language": transcript.get("language", ""),
                })
            if len(out) >= max_items:
                break
        if out:
            return out
        text = self._truncate_text(transcript.get("text_zh") or transcript.get("text") or "", 360)
        return [{"start": start_ts, "end": end_ts, "text": text}] if text else []

    def _ocr_items_for_frames(self, frames: list[dict]) -> list[dict]:
        out: list[dict] = []
        for frame in frames:
            text = self._truncate_text(frame.get("ocr_text", ""), settings.fusion_ocr_text_max_chars)
            text_zh = self._truncate_text(frame.get("ocr_text_zh", ""), settings.fusion_ocr_text_max_chars)
            if not text and not text_zh:
                continue
            out.append({
                "frame_id": frame.get("frame_id"),
                "timestamp": round(float(frame.get("timestamp") or 0.0), 2),
                "text": text,
                "text_zh": text_zh,
                "engine": frame.get("ocr_engine", ""),
                "language": frame.get("ocr_language", ""),
                "confidence": frame.get("ocr_confidence", 0.0),
            })
        return out

    def _attach_ocr_asset_rels(self, ocr_track: dict, job_root: Path) -> None:
        for state in ocr_track.get("states", []) or []:
            state["frame_asset_rel"] = self._to_job_rel(state.get("frame_path"), job_root)

    @staticmethod
    def _frame_ocr_as_external_ocr(frame_ocr: dict, timestamp: float) -> list[dict]:
        if not frame_ocr.get("text") and not frame_ocr.get("text_zh"):
            return []
        return [{
            "state_id": frame_ocr.get("state_id", ""),
            "text": frame_ocr.get("text", ""),
            "text_zh": frame_ocr.get("text_zh", ""),
            "start_ts": timestamp,
            "end_ts": timestamp,
            "sample_ts": timestamp,
            "matched_frame_ts": timestamp,
            "alignment_confidence": 1.0,
            "confidence": frame_ocr.get("confidence", 0.0),
            "confidence_label": frame_ocr.get("confidence_label", ""),
            "engine": frame_ocr.get("engine", ""),
            "language": frame_ocr.get("language", ""),
            "language_hint": frame_ocr.get("language_hint", ""),
        }]

    def _render_frame_prompt(self, external_ocr: list[dict]) -> str:
        return (
            self.prompt_set.frame_prompt
            + "\n\n外部 OCR 结果（可信文字来源，可能为空）：\n"
            + json.dumps(external_ocr, ensure_ascii=False, indent=2)
        )

    def _translate_transcript_if_needed(self, transcript: dict, video_label: str) -> dict:
        text = self._strip_asr_control_tokens(transcript.get("text"))
        cleaned_segments = []
        for segment in transcript.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            segment_text = self._strip_asr_control_tokens(segment.get("text"))
            if segment_text:
                cleaned_segments.append({**segment, "text": segment_text})
        if not text and cleaned_segments:
            text = " ".join(segment["text"] for segment in cleaned_segments)
        transcript["text"] = text
        transcript["segments"] = cleaned_segments
        language = str(transcript.get("language") or "")
        if not text:
            transcript["translation"] = {
                "translated": False,
                "skipped": True,
                "text": "",
                "reason": "no valid ASR speech text",
            }
            job_store.log(self.job_id, f"{video_label}：ASR 未识别到有效语音文本，跳过翻译")
            return transcript
        if not self.translator.should_translate(text, language, trust_language_label=True):
            return transcript

        if settings.asr_translate_engine == "qwen_text":
            job_store.log(
                self.job_id,
                f"{video_label}：开始 LLM ASR 全文翻译，model={settings.asr_translate_model}，"
                "按 Dolphin 原分段回填时间戳",
            )
            translation = self._translate_asr_segments_with_llm(transcript)
        else:
            job_store.log(self.job_id, f"{video_label}：开始 HY-MT ASR 翻译")
            translation = self.translator.translate_if_needed(
                text,
                source_language=language or "ug",
                context="video_audio",
            )
        transcript["translation"] = translation
        if translation.get("segments"):
            self._apply_asr_translation_segments(transcript, translation)
        if translation.get("text"):
            transcript["text_zh"] = translation["text"]
            detail = ""
            if translation.get("elapsed_seconds") is not None:
                detail = (
                    f"，耗时={float(translation.get('elapsed_seconds') or 0.0):.1f}s"
                    f"，prompt_chars={int(translation.get('prompt_chars') or 0)}"
                    f"，segments={int(translation.get('segment_count') or 0)}"
                )
                if translation.get("split_retry"):
                    detail += f"，自动拆批={int(translation.get('batch_count') or 0)}"
            job_store.log(self.job_id, f"{video_label}：ASR 翻译完成，译文长度={len(translation['text'])}{detail}")
        else:
            job_store.log(self.job_id, f"{video_label}：ASR 翻译未完成：{translation.get('error') or translation.get('reason')}")
        return transcript

    @staticmethod
    def _strip_asr_control_tokens(value) -> str:
        text = str(value or "").strip()
        return re.sub(r"<[^<>]{1,32}>", "", text).strip()

    def _translate_asr_segments_with_llm(self, transcript: dict) -> dict:
        segments = self._compact_asr_segments_for_translation(transcript)
        if not segments:
            return {"translated": False, "text": "", "reason": "no ASR segments"}
        started = perf_counter()
        try:
            result, prompt_chars = self._request_asr_translation_batch(
                transcript,
                segments,
                context_segments=segments,
            )
        except Exception as exc:
            if is_content_blocked(exc):
                self._record_asr_translation_gap(exc, transcript, segments)
                return {"translated": False, "text": "", "error": "audit_content_blocked", "provider": "qwen_text"}
            return {"translated": False, "text": "", "error": str(exc), "provider": "qwen_text"}

        translation = self._normalize_asr_translation(result, segments)
        if not self._asr_translation_result_complete(result, segments) and len(segments) > 1:
            finish_reason = str((result.get("_llm_meta") or {}).get("finish_reason") or "unknown")
            job_store.log(
                self.job_id,
                f"ASR 翻译返回不完整，自动按段拆批重试：segments={len(segments)}，"
                f"finish_reason={finish_reason}",
            )
            midpoint = (len(segments) + 1) // 2
            resolved_batches: list[dict] = []
            batch_attempts: list[dict] = []
            for batch in (segments[:midpoint], segments[midpoint:]):
                resolved, attempts, batch_prompt_chars = self._resolve_asr_translation_batch(
                    transcript,
                    batch,
                    context_segments=segments,
                )
                resolved_batches.extend(resolved)
                batch_attempts.extend(attempts)
                prompt_chars += batch_prompt_chars

            merged_result, missing_indexes = self._merge_asr_translation_batches(
                resolved_batches,
                segments,
            )
            translation = self._normalize_asr_translation(merged_result, segments)
            translation["raw"] = {
                "split_retry": True,
                "initial_response": result,
                "batch_attempts": batch_attempts,
            }
            translation["split_retry"] = True
            translation["batch_count"] = len(resolved_batches)
            if missing_indexes:
                preview = ",".join(str(index) for index in missing_indexes[:20])
                suffix = ",..." if len(missing_indexes) > 20 else ""
                translation["translated"] = False
                translation["error"] = (
                    "ASR translation split retry incomplete "
                    f"(missing_indexes={preview}{suffix})"
                )

        translation["elapsed_seconds"] = perf_counter() - started
        translation["prompt_chars"] = prompt_chars
        translation["segment_count"] = len(segments)
        return translation

    def _request_asr_translation_batch(
        self,
        transcript: dict,
        segments: list[dict],
        *,
        context_segments: list[dict],
    ) -> tuple[dict, int]:
        prompt = self._render_asr_translation_prompt(
            transcript=transcript,
            segments=segments,
            context_segments=context_segments,
        )
        result = self.qwen.audit_text(
            prompt,
            max_tokens=settings.asr_translate_max_tokens,
            model=settings.asr_translate_model,
            enable_thinking=settings.asr_translate_enable_thinking,
        )
        return result, len(prompt)

    def _resolve_asr_translation_batch(
        self,
        transcript: dict,
        segments: list[dict],
        *,
        context_segments: list[dict],
    ) -> tuple[list[dict], list[dict], int]:
        indexes = [int(item["index"]) for item in segments]
        try:
            result, prompt_chars = self._request_asr_translation_batch(
                transcript,
                segments,
                context_segments=context_segments,
            )
        except Exception as exc:
            if is_content_blocked(exc):
                self._record_asr_translation_gap(exc, transcript, segments)
            record = {"indexes": indexes, "error": str(exc), "result": {}}
            return [record], [record], 0

        record = {"indexes": indexes, "result": result}
        return [record], [record], prompt_chars

    def _record_asr_translation_gap(self, exc, transcript, segments):
        # Use original ASR timing, not synthetic zero timestamps from a text-only fallback.
        selected = [item for i, item in enumerate(transcript.get("segments") or [], 1)
                    if i in {seg["index"] for seg in segments}]
        self._record_audit_gap(
            exc, stage="asr_translation", label="ASR 翻译", source="video:1",
            start=selected[0].get("start") if selected else None,
            end=selected[-1].get("end") if selected else None,
        )

    @staticmethod
    def _asr_translation_result_complete(result: dict, source_segments: list[dict]) -> bool:
        if not isinstance(result, dict):
            return False
        finish_reason = str((result.get("_llm_meta") or {}).get("finish_reason") or "").lower()
        if finish_reason in {"length", "max_tokens"} or result.get("raw_response"):
            return False
        translated_indexes = set()
        for item in result.get("segments") or []:
            if not isinstance(item, dict) or not str(item.get("translation_zh") or "").strip():
                continue
            try:
                translated_indexes.add(int(item.get("index") or 0))
            except (TypeError, ValueError):
                continue
        expected_indexes = {int(item["index"]) for item in source_segments}
        return bool(expected_indexes) and expected_indexes.issubset(translated_indexes)

    @staticmethod
    def _merge_asr_translation_batches(
        records: list[dict],
        source_segments: list[dict],
    ) -> tuple[dict, list[int]]:
        expected_indexes = {int(item["index"]) for item in source_segments}
        translated_by_index: dict[int, dict] = {}
        for record in records:
            result = record.get("result") if isinstance(record.get("result"), dict) else {}
            for item in result.get("segments") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    index = int(item.get("index") or 0)
                except (TypeError, ValueError):
                    continue
                if (
                    index in expected_indexes
                    and str(item.get("translation_zh") or "").strip()
                ):
                    translated_by_index[index] = item

        merged_segments = [
            translated_by_index[int(source["index"])]
            for source in source_segments
            if int(source["index"]) in translated_by_index
        ]
        global_translation = " ".join(
            str(item.get("translation_zh") or "").strip()
            for item in merged_segments
            if str(item.get("translation_zh") or "").strip()
        )
        missing_indexes = sorted(expected_indexes - set(translated_by_index))
        return {
            "segments": merged_segments,
            "global_translation_zh": global_translation,
        }, missing_indexes

    def _compact_asr_segments_for_translation(self, transcript: dict) -> list[dict]:
        out: list[dict] = []
        for idx, seg in enumerate(transcript.get("segments") or [], start=1):
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            try:
                start = float(seg.get("start") or 0.0)
                end = float(seg.get("end") if seg.get("end") is not None else start)
            except (TypeError, ValueError):
                start = 0.0
                end = 0.0
            out.append({
                "index": idx,
                "start": round(start, 3),
                "end": round(end, 3),
                "text": text,
            })
        if out:
            return out
        text = str(transcript.get("text") or "").strip()
        return [{"index": 1, "start": 0.0, "end": 0.0, "text": text}] if text else []

    def _render_asr_translation_prompt(
        self,
        *,
        transcript: dict,
        segments: list[dict],
        context_segments: list[dict] | None = None,
    ) -> str:
        full_context = context_segments or segments
        full_source_text = "\n".join(
            f"[{item['index']}] {str(item.get('text') or '').strip()}"
            for item in full_context
        ).strip()
        payload = {
            "language": transcript.get("language") or "ug",
            "primary_asr_engine": transcript.get("asr_engine") or transcript.get("provider") or "dolphin",
            "full_source_text": full_source_text,
        }
        target_indexes = [int(item["index"]) for item in segments]
        batch_mode = target_indexes != [int(item["index"]) for item in full_context]
        if batch_mode:
            payload["target_indexes"] = target_indexes
        global_translation_scope = (
            "只合并 target_indexes 对应译文，不得包含其他 index"
            if batch_mode
            else "按顺序合并全部 index 的完整中文译文"
        )
        return (
            "你是维吾尔语 ASR 复核与中文翻译器。先完整阅读 full_source_text，把它作为一段连续讲话理解全文；"
            "方括号数字仅用于之后对齐，不是语义边界。结合全文语境复核 Dolphin 可能出现的错听、连写或非标准拼写，"
            "完成全文理解和翻译后，再将中文译文按原 index 对齐。不要合并或拆分 index；"
            "如果输入包含 target_indexes，本次只输出这些 index，且不得遗漏；否则输出全部 index。"
            "global_translation_zh 也只能合并本次要求输出的 index。"
            "不要返回或推断时间戳。\n"
            "译文应忠实、自然，不要逐词机械直译，也不要扩写原文没有的信息。"
            "如果存在 ASR 疑词，在 notes 中简短说明；不要把不确定猜测写成确定事实。\n\n"
            "只输出合法 JSON，不要输出 Markdown 或 JSON 之外的文字，字段必须完全一致：\n"
            "{\n"
            '  "segments": [\n'
            "    {\n"
            '      "index": 1,\n'
            '      "source_text": "该 index 的原 ASR 文本",\n'
            '      "translation_zh": "中文译文",\n'
            '      "confidence": "high|medium|low",\n'
            '      "notes": "必要时说明 ASR 疑词，否则为空"\n'
            "    }\n"
            "  ],\n"
            f'  "global_translation_zh": "{global_translation_scope}"\n'
            "}\n\n"
            + "输入 JSON：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
        )

    def _normalize_asr_translation(self, result: dict, source_segments: list[dict]) -> dict:
        raw_segments = result.get("segments") or []
        by_index = {}
        for item in raw_segments:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            if index:
                by_index[index] = item
        segments = []
        for source in source_segments:
            item = by_index.get(source["index"], {})
            translation = self._truncate_text(item.get("translation_zh", ""), 500)
            segments.append({
                "index": source["index"],
                "start": source["start"],
                "end": source["end"],
                "source_text": source["text"],
                "source_text_mms": "",
                "translation_zh": translation,
                "mms_reference_used": False,
                "confidence": str(item.get("confidence") or "medium").lower(),
                "notes": self._truncate_text(item.get("notes", ""), 180),
            })
        global_text = self._truncate_text(
            result.get("global_translation_zh", "") or " ".join(seg["translation_zh"] for seg in segments if seg["translation_zh"]),
            settings.transcript_max_chars,
        )
        normalized = {
            "translated": bool(global_text),
            "provider": "qwen_text",
            "model": settings.asr_translate_model,
            "text": global_text,
            "segments": segments,
            "raw": result,
        }
        raw_response = str(result.get("raw_response") or "")
        if raw_response and not global_text:
            normalized["error"] = (
                "ASR translation returned incomplete or invalid JSON "
                f"(response_chars={len(raw_response)})"
            )
        return normalized

    @staticmethod
    def _apply_asr_translation_segments(transcript: dict, translation: dict) -> None:
        translated_by_index = {
            int(item.get("index") or 0): item
            for item in translation.get("segments") or []
            if isinstance(item, dict)
        }
        updated = []
        for idx, seg in enumerate(transcript.get("segments") or [], start=1):
            item = translated_by_index.get(idx)
            if item:
                seg = {
                    **seg,
                    "source_text_dolphin": seg.get("text", ""),
                    "source_text_mms": item.get("source_text_mms", ""),
                    "translation_zh": item.get("translation_zh", ""),
                    "mms_reference_used": item.get("mms_reference_used", False),
                    "translation_confidence": item.get("confidence", ""),
                    "translation_notes": item.get("notes", ""),
                }
            else:
                seg = {
                    **seg,
                    "source_text_dolphin": seg.get("text", ""),
                    "source_text_mms": "",
                }
            updated.append(seg)
        transcript["segments"] = updated

    def _persist_asr_raw(self, transcript: dict, target: Path, job_root: Path) -> dict:
        raw_payload = {}
        if transcript.get("raw") is not None:
            raw_payload["dolphin_raw"] = transcript.pop("raw")
        if transcript.get("mms_raw") is not None:
            raw_payload["mms_raw"] = transcript.pop("mms_raw")
        translation = transcript.get("translation") or {}
        if translation.get("raw") is not None:
            raw_payload["translation_raw"] = translation.pop("raw")
        mms = transcript.get("mms") or {}
        if mms.get("raw") is not None:
            raw_payload["mms_raw"] = mms.pop("raw")
        if not raw_payload:
            return transcript
        self._write_execution_json(target, raw_payload)
        transcript["asr_raw_path"] = str(target)
        transcript["asr_raw_rel"] = self._to_job_rel(str(target), job_root)
        return transcript
