from __future__ import annotations

import argparse
import logging
import json
import socket
import sqlite3
from datetime import datetime, timedelta
import threading
import time
from contextlib import AbstractContextManager
from typing import Any, Callable
from uuid import uuid4

from pydantic import ValidationError

from backend.task_admission.execution import collection_recovery_protocol
from backend.audit_agent.manual_review import is_pending_report_review
from backend.audit_agent.ingestion import (
    SELECTED_CONTENT_PAYLOAD_UNAVAILABLE,
    SelectedContentPayloadUnavailableError,
)
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.geographic_recovery import GeographicCaptureDeferred
from backend.audit_agent.job_state import RECOVERABLE_CRAWL_FAILURE_CODES, failure_from_job
from backend.hermes_runtime.service import HermesInvestigationAgentService

from .adapters import (
    AuditPipelineExecutionAdapter,
    ProductSessionAdapter,
    R31ReportAdapter,
)
from .contracts import (
    InvestigationRun,
    ResolvedExecutionConfiguration,
    RunStatus,
    parse_confirmed_configuration_snapshot,
)
from .errors import (
    AuthoritativeAuditProviderUnavailableError,
    CrawlerAccountAuthenticationRequiredError,
    LeaseLostError,
)
from .ports import ExecutionAdapter, ReportAdapter, ReportSessionAdapter
from .store import InvestigationCreationStore


logger = logging.getLogger(__name__)


class InvestigationWorker:
    """Single-process M3 worker with durable recovery and fencing."""

    def __init__(
        self,
        store: InvestigationCreationStore,
        *,
        execution_adapter: ExecutionAdapter,
        report_adapter: ReportAdapter,
        session_adapter: ReportSessionAdapter,
        worker_id: str | None = None,
        lease_timeout_seconds: int = 300,
        heartbeat_interval_seconds: float = 30.0,
        lifecycle_hook: Callable[[str, InvestigationRun, str], None] | None = None,
    ) -> None:
        self.store = store
        self.execution_adapter = execution_adapter
        if isinstance(execution_adapter, AuditPipelineExecutionAdapter):
            execution_adapter.creation_store = store
        self.report_adapter = report_adapter
        self.session_adapter = session_adapter
        from backend.audit_agent.config import settings
        self.execution_capacity = settings.task_execution_capacity
        self.worker_id = worker_id or f"{socket.gethostname()}:{uuid4().hex[:8]}"
        self.lease_timeout_seconds = max(1, int(lease_timeout_seconds))
        self.heartbeat_interval_seconds = max(0.05, float(heartbeat_interval_seconds))
        self.lifecycle_hook = lifecycle_hook

    def run_once(self) -> InvestigationRun | None:
        if not self.store.admission.enabled:
            return self._run_once()
        from backend.task_admission.scheduler import dispatch
        return dispatch(self)

    def _run_once(self, task_id=None) -> InvestigationRun | None:
        run = self.store.claim_next(
            self.worker_id,
            lease_timeout_seconds=self.lease_timeout_seconds,
            task_id=task_id,
        )
        if run is None:
            return None
        try:
            from contextlib import nullcontext
            from backend.task_admission.execution import execution_context
            from backend.task_admission.store import AdmissionError
            admission = self.store.admission
            if admission.enabled:
                try:
                    admission.start(run.id, run.claim_token)
                except AdmissionError as exc:
                    if exc.code == 'CRAWLER_ACCOUNT_FORBIDDEN':
                        try:
                            if self.store.defer_unstarted_account_selection(run.id, run.claim_token):
                                return self.store.get_run_for_worker(run.id)
                        except AdmissionError as changed:
                            exc = changed  # User/task authority is not an account-selection retry.
                    return self.store.mark_failed(run.id,run.claim_token,error_code=exc.code,error_message=str(exc))
            with execution_context(admission,run.id,run.claim_token) if admission.enabled else nullcontext():
                if run.status == RunStatus.REPORT_GENERATING:
                    return self._finish_report(run, allow_generation=False)
                if run.recovery_required:
                    return self._recover_execution(run)
                return self._execute_claimed_run(run)
        except LeaseLostError:
            return self.store.get_run_for_worker(run.id)

    def run_forever(self, *, poll_seconds: float = 1.0, stop_event=None) -> None:
        while stop_event is None or not stop_event.is_set():
            try:
                completed = self.run_once()
            except Exception:
                logger.exception("Task worker retained durable state after an execution error")
                completed = None
            if completed is None:
                time.sleep(max(0.05, poll_seconds))

    def _execute_claimed_run(self, run: InvestigationRun) -> InvestigationRun:
        configuration = self._validated_configuration_or_fail(run, refresh_stale_routes=True)
        if isinstance(configuration, InvestigationRun):
            return configuration
        snapshot = parse_confirmed_configuration_snapshot(run.confirmed_configuration)
        schema_version = snapshot.schema_version
        try:
            with self._lease(run) as lease:
                lease.assert_owned()
                job_id = self.execution_adapter.ensure_job(run)
                self._notify("after_job_created", run, job_id)
                lease.assert_owned()
                run = self.store.bind_job(run.id, run.claim_token, job_id)
                lease.assert_owned()
                self._validate_account_before_execution(
                    configuration, job_id, schema_version=schema_version
                )
                run = self.store.mark_pipeline_started(run.id, run.claim_token)
                lease.assert_owned()
                pipeline_configuration = dict(configuration)
                # This internal projection scopes the SQL selection contract to
                # confirmed Investigation Runs without changing ordinary Jobs.
                pipeline_configuration["_confirmed_analyze_limit"] = int(
                    snapshot.execution.analyze_limit
                )
                if schema_version in {
                    "investigation-run-config-v3",
                    "investigation-run-config-v4",
                    "investigation-run-config-v5",
                }:
                    pipeline_configuration["_authoritative_m3_contract"] = True
                self._run_pipeline_with_recovery(run, job_id, pipeline_configuration, lease)
                lease.assert_owned()
                run = self.store.mark_pipeline_returned(run.id, run.claim_token)
        except LeaseLostError:
            raise
        except RecoveryDeferred as exc:
            return self._interrupt_collection_recovery(run, exc)
        except GeographicCaptureDeferred as exc:
            return self.store.mark_interrupted(run.id, run.claim_token,
                error_code="geographic_preflight_deferred", error_message=str(exc))
        except CrawlerAccountAuthenticationRequiredError as exc:
            self._invalidate_job_for_account(run, exc)
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=exc.code,
                error_message=str(exc),
            )
        except AuthoritativeAuditProviderUnavailableError as exc:
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=exc.code,
                error_message=str(exc),
            )
        except Exception as exc:
            if not self.store.owns_claim(run.id, run.claim_token):
                raise LeaseLostError("Run lease was lost during Pipeline execution") from exc
            if run.pipeline_started_at or self.store.get_run_for_worker(
                run.id
            ).pipeline_started_at:
                return self.store.mark_interrupted(
                    run.id,
                    run.claim_token,
                    error_code="pipeline_result_unknown",
                    error_message=str(exc)
                    or "AuditPipeline execution result is unknown.",
                )
            if self.store.admission.enabled:
                self.store.admission.system_fault(run.id, run.claim_token, "job_creation_failed")
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code="job_creation_failed",
                error_message=str(exc),
            )
        self._notify("after_pipeline_returned", run, job_id)
        return self._classify_job_result(run, job_id)

    def _recover_execution(self, run: InvestigationRun) -> InvestigationRun:
        recovery = self._collection_recovery_enabled(run) or self._upload_recovery_enabled(run)
        command = self.store.take_local_resume(run.id, run.claim_token, include_started=True) if recovery else self.store.take_local_resume(run.id, run.claim_token)
        if command:
            if command["state"] == "cancelled":
                return self._finish_cancelled_resume(run)
            return self._execute_local_resume(run, command)
        configuration = self._validated_configuration_or_fail(run)
        if isinstance(configuration, InvestigationRun):
            return configuration
        deterministic_job_id = self.execution_adapter.job_id_for_run(run.id)
        if run.job_id and run.job_id != deterministic_job_id:
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code="job_binding_conflict",
                error_message="Run Job does not match its deterministic identity.",
            )
        job_state = self.execution_adapter.get_job_state(deterministic_job_id)
        if job_state is None:
            if run.pipeline_started_at:
                return self.store.mark_interrupted(
                    run.id,
                    run.claim_token,
                    error_code="started_pipeline_job_missing",
                    error_message="Pipeline was marked started but its Job is missing.",
                )
            return self._execute_claimed_run(run)

        if not run.job_id:
            run = self.store.bind_job(run.id, run.claim_token, deterministic_job_id)
        status = str(job_state.get("status") or "")
        if recovery and status not in {"completed", "failed", "stopped", "interrupted",
                                       "crawl_paused", "analysis_stopped", "analysis_paused"}:
            control = job_state.get("control") or {}
            if self._upload_recovery_enabled(run) and any(control.get(key) for key in
                    ("analysis_paused", "analysis_stop_requested", "stop_all_requested")):
                with self._lease(run) as lease:
                    lease.assert_owned()
                    stopped = control.get("stop_all_requested") or control.get("analysis_stop_requested")
                    self.execution_adapter.job_store.update(run.job_id,
                        status="analysis_stopped" if stopped else "analysis_paused",
                        analysis_status="stopped" if stopped else "paused")
                return self._classify_job_result(run, deterministic_job_id)
            return self._continue_collection(run, configuration)
        if status == "queued":
            if run.pipeline_started_at:
                return self.store.mark_interrupted(
                    run.id,
                    run.claim_token,
                    error_code="queued_job_after_pipeline_start",
                    error_message=(
                        "Pipeline start was persisted but Job execution is not provably unstarted."
                    ),
                )
            return self._execute_claimed_run(run)
        return self._classify_job_result(run, deterministic_job_id, job_state=job_state)

    def _interrupt_collection_recovery(self, run, exc):
        if self._collection_recovery_enabled(run) and exc.reason in {
                'wait_budget_exhausted', 'execution_budget_exhausted', 'platform_verification_required',
                'launch_budget_exhausted', 'request_budget_exhausted',
                'recovery_summary_reconciliation_required',
                'geographic_summary_reconciliation_required',
                'recovery_summary_publication_unknown'} or (
                exc.reason == 'creator_delivery_reconciliation_required'
                and self._collection_recovery_enabled(run, crawl_mode='creator')):
            with self._lease(run) as lease:
                lease.assert_owned()
                jobs = self.execution_adapter.job_store
                current = jobs.get(run.job_id) or {}
                changes = {}
                if current.get('status') in {'queued', 'running', 'analysis_running'}:
                    changes['status'] = 'interrupted'
                if current.get('crawl_status') in {'queued', 'running'}:
                    changes['crawl_status'] = 'interrupted'
                if changes:
                    jobs.update(run.job_id, **changes)
        return self.store.mark_interrupted(run.id, run.claim_token,
            error_code='collection_recovery_' + exc.reason, error_message=exc.reason)

    @staticmethod
    def _upload_recovery_enabled(run):
        execution = (getattr(run, "confirmed_configuration", None) or {}).get("execution") or {}
        return execution.get("platform") == "local" and execution.get("crawl_mode") == "upload" and bool(execution.get("upload_manifest"))

    def _collection_recovery_enabled(self, run, *, crawl_mode=None):
        if not self.store.admission.enabled:
            return False
        row = self.store.admission.for_task(run.id)
        if not row or row["kind"] != "investigation":
            return False
        payload = json.loads(row["payload_json"])
        protocol = collection_recovery_protocol(payload)
        if crawl_mode is not None:
            return protocol == 1 and payload.get('crawl_mode') == crawl_mode
        return protocol is not None

    def _run_pipeline_with_recovery(self, run, job_id, configuration, lease):
        recovery = self._collection_recovery_enabled(run)
        if not recovery:
            self.execution_adapter.run_pipeline(job_id, configuration)
            return
        while True:
            lease.assert_owned()
            state = self.execution_adapter.get_job_state(job_id) or {}
            control = state.get("control") or {}
            analysis_only = configuration.get('_resume_action') in {'resume_analysis', 'backfill_analysis', 'finish_collection'}
            if control.get('stop_all_requested') or (not analysis_only and (
                    control.get('crawl_stop_requested') or state.get('status') in {'stopped', 'crawl_paused'})):
                raise RecoveryDeferred("user_stopped")
            if not analysis_only and state.get("status") == "failed":
                raise RecoveryDeferred("existing_failure_requires_review")
            try:
                self.execution_adapter.run_pipeline(job_id, configuration)
                return
            except RecoveryDeferred as exc:
                if (exc.reason == 'creator_delivery_reconciliation_required'
                        and self._collection_recovery_enabled(run, crawl_mode='creator')):
                    raise
                runner = getattr(exc, "recovery_runner", None)
                if runner is None or configuration.get('_resume_action') == 'finish_collection':
                    raise
                # This call owns the durable cumulative wait ledger. It only
                # returns after reconciliation permits replacement work; final
                # budget/hard-stop defers propagate, never reset a new timer.
                runner.wait_for_resume(exc.reason)
                configuration = {**configuration, "_resume_action": "resume_crawl"}

    def _continue_collection(self, run, configuration):
        failure = self._verify_job_or_fail(run)
        if failure is not None:
            return failure
        snapshot = parse_confirmed_configuration_snapshot(run.confirmed_configuration)
        configuration = {**configuration, "_resume_action": ("resume_analysis" if self._upload_recovery_enabled(run) else "resume_crawl"),
            "_confirmed_analyze_limit": int(snapshot.execution.analyze_limit),
            "_authoritative_m3_contract": True}
        try:
            with self._lease(run) as lease:
                lease.assert_owned()
                self._run_pipeline_with_recovery(run, run.job_id, configuration, lease)
                lease.assert_owned()
                run = self.store.mark_pipeline_returned(run.id, run.claim_token)
        except LeaseLostError:
            raise
        except RecoveryDeferred as exc:
            return self._interrupt_collection_recovery(run, exc)
        except Exception as exc:
            return self.store.mark_interrupted(run.id, run.claim_token,
                error_code="collection_result_unknown", error_message=str(exc))
        return self._classify_job_result(run, run.job_id)

    def _finish_cancelled_resume(self, run):
        jobs = self.execution_adapter.job_store

        def project(action):
            if action == "stop_all":
                jobs.update(run.job_id, status="stopped", crawl_status="stopped", analysis_status="stopped")
                if not self._collection_recovery_enabled(run):
                    jobs.update_control(run.job_id, stop_all_requested=False)
            elif action == "pause_crawl":
                jobs.update(run.job_id, status="crawl_paused", crawl_status="stopped")
            elif action == "pause_analysis":
                jobs.update(run.job_id, status="analysis_paused", analysis_status="paused")
            elif action == "stop_analysis":
                jobs.update(run.job_id, status="analysis_stopped", analysis_status="stopped")

        # The creation-DB writer fence serializes all Job writes and command
        # completion with claim replacement and new pause/stop instructions.
        self.store.finish_cancelled_local_resume(
            run.id, run.claim_token, run.job_id, project=project)
        # This transition rechecks ownership after the projection fence releases.
        return self.store.mark_interrupted(run.id, run.claim_token,
            error_code="audit_job_stopped", error_message="恢复排队后收到暂停或停止指令。")

    def _execute_local_resume(self, run, command):
        recovery = self._collection_recovery_enabled(run) or self._upload_recovery_enabled(run)
        if recovery and command["state"] == "started":
            current = self.execution_adapter.get_job_state(run.job_id) or {}
            if current.get("status") in {"completed", "failed"}:
                self.store.finish_local_resume(run.id, run.claim_token, command["request_key"])
                return self._classify_job_result(run, run.job_id, job_state=current)
        if command["action"] == "resume_crawl" and not recovery:
            from backend.audit_agent.geographic_recovery import geographic_resume_message
            from backend.audit_agent.geographic_status import geographic_resume_blocker
            jobs = self.execution_adapter.job_store
            blocker = geographic_resume_blocker(jobs.get(run.job_id) or {}, jobs.db_path)
            if blocker:
                return self.store.mark_interrupted(run.id, run.claim_token,
                    error_code=blocker, error_message=geographic_resume_message(blocker))
        configuration = self._validated_configuration_or_fail(run,
            refresh_stale_routes=command["action"] == "resume_crawl",
            validate_dynamic=command["action"] == "resume_crawl")
        if isinstance(configuration, InvestigationRun):
            return configuration
        failure = self._verify_job_or_fail(run)
        if failure is not None:
            return failure
        snapshot = parse_confirmed_configuration_snapshot(run.confirmed_configuration)
        configuration["_confirmed_analyze_limit"] = int(snapshot.execution.analyze_limit)
        configuration["_authoritative_m3_contract"] = snapshot.schema_version in {
            "investigation-run-config-v3", "investigation-run-config-v4", "investigation-run-config-v5"}
        configuration["_resume_action"] = command["action"]
        started = None
        try:
            with self._lease(run) as lease:
                lease.assert_owned()
                def prepare():
                    jobs = self.execution_adapter.job_store
                    if command["action"] == "resume_crawl":
                        current = jobs.get(run.job_id) or {}
                        if (current.get('control') or {}).get('collection_finalized'):
                            raise ValueError('Collection already finalized')
                        epoch = int((current.get("control") or {}).get("crawl_epoch") or 0) + 1
                        jobs.update_control(run.job_id, crawl_stop_requested=False,
                            stop_all_requested=False, failure={}, crawl_epoch=epoch)
                        if recovery:
                            # Only a newly authorized queued command may reopen
                            # the Job. A started command never repeats prepare.
                            jobs.update(run.job_id, status="running")
                    else:
                        jobs.update_control(run.job_id, analysis_paused=False,
                            analysis_stop_requested=False, stop_all_requested=False)
                        if command['action'] == 'finish_collection':
                            jobs.update_control(run.job_id, collection_finalized=True)
                            jobs.update(run.job_id, crawl_status='stopped', error='')
                started = self.store.take_local_resume(run.id, run.claim_token, start=True, prepare=prepare,
                    include_started=recovery, request_key=command["request_key"])
                if started is not None:
                    self._run_pipeline_with_recovery(run, run.job_id, configuration, lease)
                lease.assert_owned()
                if started is not None:
                    self.store.finish_local_resume(run.id, run.claim_token, command["request_key"])
            if started is None:
                return self._finish_cancelled_resume(run)
            return self._classify_job_result(run, run.job_id)
        except LeaseLostError:
            raise
        except RecoveryDeferred as exc:
            # The typed command outcome is now known (deferred, not success).
            # Finish only its original token; pending READs/budgets stay intact.
            if started is not None:
                self.store.finish_local_resume(run.id, run.claim_token, command["request_key"])
            return self._interrupt_collection_recovery(run, exc)
        except GeographicCaptureDeferred as exc:
            self.store.finish_local_resume(run.id, run.claim_token, command["request_key"])
            return self.store.mark_interrupted(run.id, run.claim_token,
                error_code="geographic_preflight_deferred", error_message=str(exc))
        except Exception as exc:
            return self.store.mark_interrupted(run.id, run.claim_token,
                error_code="collection_result_unknown" if started is not None else "resume_preparation_failed",
                error_message=str(exc))

    def _classify_job_result(
        self,
        run: InvestigationRun,
        job_id: str,
        *,
        job_state: dict[str, Any] | None = None,
    ) -> InvestigationRun:
        if self.store.admission.enabled:
            row = self.store.admission.for_task(run.id)
            if row and row["decision"] == "CANCELLED":
                return self.store.mark_failed(run.id,run.claim_token,error_code="task_cancelled",error_message="任务已取消。")
        failure = self._verify_job_or_fail(run)
        if failure is not None:
            return failure
        state = job_state or self.execution_adapter.get_job_state(job_id)
        if state is None:
            return self.store.mark_interrupted(
                run.id,
                run.claim_token,
                error_code="job_result_missing",
                error_message="Job state is unavailable after AuditPipeline returned.",
            )
        status = str(state.get("status") or "")
        if status == "failed":
            error_message = str(state.get("error") or "AuditPipeline Job failed.")
            structured_failure = failure_from_job(state)
            error_code = str(structured_failure.get("code") or "")
            if not error_code:
                # Compatibility for Jobs created before structured failure
                # metadata was persisted.
                error_code = (
                    SELECTED_CONTENT_PAYLOAD_UNAVAILABLE
                    if error_message.startswith(f"{SELECTED_CONTENT_PAYLOAD_UNAVAILABLE}:")
                    else "crawler_account_login_required"
                    if error_message.startswith("crawler_account_login_required:")
                    else "crawler_account_verification_required"
                    if error_message.startswith("crawler_account_verification_required:")
                    else "crawler_rate_limited"
                    if error_message.startswith("crawler_rate_limited:")
                    else "audit_provider_unavailable"
                    if error_message.startswith("audit_provider_unavailable:")
                    else "audit_provider_failed"
                    if error_message.startswith("audit_provider_failed:")
                    else "no_valid_content_selected"
                    if error_message.startswith("no_valid_content_selected:")
                    else "audit_job_failed"
                )
            if error_code in RECOVERABLE_CRAWL_FAILURE_CODES:
                return self.store.mark_interrupted(
                    run.id, run.claim_token,
                    error_code=error_code, error_message=error_message,
                )
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=error_code,
                error_message=error_message,
            )
        if status in {
            "stopped",
            "interrupted",
            "crawl_paused",
            "analysis_stopped",
            "analysis_paused",
        }:
            return self.store.mark_interrupted(
                run.id,
                run.claim_token,
                error_code="audit_job_stopped",
                error_message=f"Job stopped with status: {status}",
            )
        if status != "completed":
            return self.store.mark_interrupted(
                run.id,
                run.claim_token,
                error_code="collection_result_unknown",
                error_message=f"Job has non-final status: {status or 'unknown'}",
            )
        snapshot = parse_confirmed_configuration_snapshot(run.confirmed_configuration)
        if self._collection_recovery_enabled(run) or snapshot.execution.crawl_mode == 'detail':
            binding = self.store.get_report_binding(run.id)
            # A started/published report already froze its evidence. Preserve its
            # existing receipt reconciliation and never replay its Provider.
            if binding is None or binding.state == 'RESERVED':
                try:
                    with self._lease(run) as lease:
                        lease.assert_owned()
                        self.execution_adapter.refresh_collection_recovery_summary(run)
                        lease.assert_owned()
                except RecoveryDeferred as exc:
                    return self.store.mark_interrupted(run.id, run.claim_token,
                        error_code='collection_recovery_' + exc.reason, error_message=str(exc))
        failed_posts = int((state.get("task_stats") or {}).get("failed_analysis_count") or 0)
        completed_posts = int((state.get("task_stats") or {}).get("completed_analysis_count") or 0)
        if snapshot.execution.auto_analyze is not None and int((state.get("task_stats") or {}).get("queued_analysis_count") or 0) > 0:
            return self.store.mark_interrupted(run.id, run.claim_token,
                error_code="analysis_pending", error_message="采集已完成，仍有待分析内容，可继续分析。")
        if snapshot.execution.geographic_plan is not None:
            from backend.audit_agent.geographic_status import classify_geographic_status
            control = state.get("control") or {}
            classification = classify_geographic_status(
                control.get("geographic_selection"), collection_finalized=control.get("collection_finalized") is True)
            if classification['status'] == 'incomplete':
                return self.store.mark_interrupted(run.id, run.claim_token,
                    error_code=classification['reason'], error_message="地域采集或交付尚未完成，需核对执行记录。")
            if classification['status'] == 'empty' and int((state.get('task_stats') or {}).get('ingested_count') or 0) == 0:
                return self.store.mark_audit_completed(run.id, run.claim_token)
        if (
            int((state.get("task_stats") or {}).get("ingested_count") or 0) == 0
            and (state.get("control") or {}).get("no_suspicious_content") is True
        ):
            # 初筛所有词都没有可疑内容：正常结束，没有可生成报告的内容
            return self.store.mark_audit_completed(run.id, run.claim_token)
        gate_failure = self._completion_gate_failure(run, state=state, allow_failed_posts=failed_posts > 0)
        if gate_failure is not None:
            error_code, error_message = gate_failure
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=error_code,
                error_message=error_message,
            )
        if completed_posts < 1:
            # Processing is drained, but a report cannot be built without at
            # least one authoritative completed audit result.
            return self.store.mark_audit_completed(run.id, run.claim_token)
        run = self.store.mark_report_generating(run.id, run.claim_token)
        return self._finish_report(run, allow_generation=True)

    def _finish_report(
        self, run: InvestigationRun, *, allow_generation: bool
    ) -> InvestigationRun:
        if not run.job_id:
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code="report_job_missing",
                error_message="REPORT_GENERATING Run has no Job binding.",
            )
        state = self.execution_adapter.get_job_state(run.job_id)
        failed_posts = int(
            ((state or {}).get("task_stats") or {}).get("failed_analysis_count")
            or 0
        )
        gate_failure = self._completion_gate_failure(
            run,
            state=state,
            allow_failed_posts=failed_posts > 0,
        )
        if gate_failure is not None:
            error_code, error_message = gate_failure
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=error_code,
                error_message=error_message,
            )
        binding = self.store.get_report_binding(run.id)
        if binding is None:
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code="report_generation_binding_missing",
                error_message="REPORT_GENERATING Run has no generation binding.",
            )

        try:
            published = self.report_adapter.find_published(
                run.job_id, r31_run_id=binding.r31_run_id
            )
            if published is None and not allow_generation:
                return self.store.mark_interrupted(
                    run.id,
                    run.claim_token,
                    error_code="report_generation_result_unknown",
                    error_message=(
                        "The prior report generation lease expired without a published result; "
                        "automatic Provider replay is fenced."
                    ),
                )
            if published is None and binding.state != "RESERVED":
                return self.store.mark_interrupted(
                    run.id,
                    run.claim_token,
                    error_code="report_generation_result_unknown",
                    error_message="R3.1 generation started but has no published result.",
                )

            report_version_id = published or ""
            if not report_version_id:
                with self._lease(run) as lease:
                    lease.assert_owned()

                    def bind_generation(
                        r31_run_id: str, generated_report_version_id: str
                    ) -> None:
                        self.store.bind_report_generation_started(
                            run.id,
                            generation_key=binding.generation_key,
                            r31_run_id=r31_run_id,
                            report_version_id=generated_report_version_id,
                        )
                        lease.assert_owned()

                    report_version_id = self.report_adapter.generate(
                        run.job_id,
                        on_generation_started=bind_generation,
                        **({'verified_configuration': self.execution_adapter.verify_run_job(run)}
                           if parse_confirmed_configuration_snapshot(run.confirmed_configuration).execution.crawl_mode in {'detail', 'upload'} else {}),
                    )
                    lease.assert_owned()
            return self._complete_published_report(run, report_version_id)
        except LeaseLostError:
            raise
        except Exception as exc:
            return self._recover_report_exception(run, exc)

    def _complete_published_report(
        self, run: InvestigationRun, report_version_id: str
    ) -> InvestigationRun:
        self.report_adapter.verify_published(report_version_id, task_id=run.job_id)
        self.store.mark_report_binding_published(
            run.id,
            run.claim_token,
            report_version_id=report_version_id,
        )
        self._notify("after_report_published", run, report_version_id)
        with self._lease(run) as lease:
            lease.assert_owned()
            report_session_id = self.session_adapter.ensure_session(
                run.id, report_version_id, owner_principal=run.owner_principal
            )
            lease.assert_owned()
        self._notify("after_session_created", run, report_version_id)
        return self.store.mark_published(
            run.id,
            run.claim_token,
            report_version_id=report_version_id,
            report_session_id=report_session_id,
        )

    def _recover_report_exception(
        self, run: InvestigationRun, original_error: Exception
    ) -> InvestigationRun:
        if not self.store.owns_claim(run.id, run.claim_token):
            raise LeaseLostError("Run lease was lost during report generation") from original_error
        try:
            binding = self.store.get_report_binding(run.id)
            published = (
                self.report_adapter.find_published(
                    run.job_id,
                    r31_run_id=binding.r31_run_id if binding else "",
                )
                if binding is not None
                else None
            )
        except Exception as discovery_error:
            if not self.store.owns_claim(run.id, run.claim_token):
                raise LeaseLostError(
                    "Run lease was lost while reconciling report publication"
                ) from discovery_error
            return self.store.mark_interrupted(
                run.id,
                run.claim_token,
                error_code="report_generation_result_unknown",
                error_message=(
                    f"{original_error}; publication lookup failed: {discovery_error}"
                ),
            )
        if not published:
            return self.store.mark_interrupted(
                run.id,
                run.claim_token,
                error_code="report_generation_result_unknown",
                error_message=str(original_error)
                or "R3.1 generation result is unknown; automatic replay is fenced.",
            )
        try:
            return self._complete_published_report(run, published)
        except LeaseLostError:
            raise
        except Exception as completion_error:
            if not self.store.owns_claim(run.id, run.claim_token):
                raise LeaseLostError(
                    "Run lease was lost while finalizing a published report"
                ) from completion_error
            return self.store.defer_report_completion(
                run.id,
                run.claim_token,
                error_message=(
                    f"Published ReportVersion {published} requires finalization retry: "
                    f"{completion_error}"
                ),
            )

    def _verify_job_or_fail(self, run):
        validator = getattr(self.execution_adapter, "verify_run_job", None)
        if not callable(validator):
            return None
        try:
            validator(run)
        except (ValueError, RuntimeError, KeyError, TypeError) as exc:
            return self.store.mark_failed(run.id, run.claim_token,
                error_code="frozen_execution_mismatch", error_message=str(exc))
        return None

    def _validated_configuration_or_fail(
        self, run: InvestigationRun, *, refresh_stale_routes: bool = False, validate_dynamic: bool = True
    ) -> dict[str, Any] | InvestigationRun:
        try:
            snapshot = parse_confirmed_configuration_snapshot(
                run.confirmed_configuration
            )
            configuration = ResolvedExecutionConfiguration.model_validate(
                snapshot.execution.model_dump(mode="json")
            ).model_dump(mode="json")
            if snapshot.schema_version in {
                "investigation-run-config-v3",
                "investigation-run-config-v4",
                "investigation-run-config-v5",
            }:
                if refresh_stale_routes:
                    self._refresh_local_routes(run, configuration)
                validator = getattr(
                    self.execution_adapter,
                    "validate_m3_configuration",
                    None,
                )
                if validate_dynamic and callable(validator):
                    validator(configuration, schema_version=snapshot.schema_version,
                              job_id=self.execution_adapter.job_id_for_run(run.id))
            return configuration
        except CrawlerAccountAuthenticationRequiredError as exc:
            self._invalidate_job_for_account(run, exc)
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=exc.code,
                error_message=str(exc),
            )
        except AuthoritativeAuditProviderUnavailableError as exc:
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code=exc.code,
                error_message=str(exc),
            )
        except (ValidationError, ValueError) as exc:
            return self.store.mark_failed(
                run.id,
                run.claim_token,
                error_code="invalid_confirmed_configuration",
                error_message=str(exc),
            )

    def _refresh_local_routes(
        self, run: InvestigationRun, configuration: dict[str, Any]
    ) -> None:
        from backend.audit_agent.account_rotation import AccountRotationManager
        from backend.audit_agent.config import settings

        # Authenticated dispatch already refreshes under the scheduler. Local
        # dispatch must do so before dynamic eligibility rejects a stale route.
        if (
            self.store.admission.enabled
            or settings.app_auth_mode != "disabled"
            or not configuration.get("run_crawler", True)
            or configuration.get("platform") != "dy"
        ):
            return
        account_store = getattr(self.execution_adapter, "crawler_account_store", None)
        if account_store is None:
            return
        # Disabled-auth mode uses the same local pool as AuditPipeline and
        # passes the frozen owner to the existing route authority. Refresh
        # retains account leases, durable refresh claims and risk fences.
        authorized_ids = {account["id"] for account in account_store.list(platform="dy")}
        with self._lease(run) as lease:
            lease.assert_owned()
            AccountRotationManager(account_store).refresh_authorized(
                "dy", run.owner_principal, authorized_ids
            )
            lease.assert_owned()

    def _validate_account_before_execution(
        self,
        configuration: dict[str, Any],
        job_id: str,
        *,
        schema_version: str,
    ) -> None:
        validator = getattr(
            self.execution_adapter,
            "validate_execution_configuration",
            None,
        )
        try:
            if callable(validator) and schema_version in {
                "investigation-run-config-v3",
                "investigation-run-config-v4",
                "investigation-run-config-v5",
            }:
                validator(configuration, schema_version=schema_version, job_id=job_id)
        except CrawlerAccountAuthenticationRequiredError:
            invalidator = getattr(
                self.execution_adapter,
                "invalidate_job_for_account",
                None,
            )
            if callable(invalidator):
                invalidator(job_id, "crawler account login is required")
            raise

    def _completion_gate_failure(
        self,
        run: InvestigationRun,
        *,
        state: dict[str, Any] | None = None,
        allow_failed_posts: bool = False,
    ) -> tuple[str, str] | None:
        if not run.job_id:
            return "job_result_missing", "Run has no Job binding."
        snapshot = parse_confirmed_configuration_snapshot(run.confirmed_configuration)
        authoritative_m3 = snapshot.schema_version in {
            "investigation-run-config-v3",
            "investigation-run-config-v4",
            "investigation-run-config-v5",
        }
        analyze_limit = int(snapshot.execution.analyze_limit)
        state = state or self.execution_adapter.get_job_state(run.job_id)
        if state is None:
            return "job_result_missing", "Job state is unavailable before completion."
        if snapshot.execution.geographic_plan is not None:
            from backend.audit_agent.geographic_status import geographic_completion_failure
            control = state.get("control") or {}
            geographic_failure = geographic_completion_failure(
                control.get("geographic_selection"), collection_finalized=control.get("collection_finalized") is True)
            if geographic_failure:
                return geographic_failure
        stats = dict(state.get("task_stats") or {})
        ingested = int(stats.get("ingested_count") or 0)
        if snapshot.execution.geographic_plan is not None and (state.get("control") or {}).get("geographic_selection", {}).get("handed_off") != ingested:
            return "geographic_membership_count_mismatch", "地域交付数量与正式入库数量不一致。"
        pending = int(stats.get("pending_analysis_count") or 0)
        analyzing = int(stats.get("analyzing_count") or 0)
        completed = int(stats.get("completed_analysis_count") or 0)
        failed = int(stats.get("failed_analysis_count") or 0) if allow_failed_posts else 0
        if ingested < 1:
            return "no_valid_content_selected", "No valid content was selected for analysis."
        if snapshot.execution.auto_analyze is None and (analyze_limit < 1 or ingested > analyze_limit):
            return (
                "ingested_count_exceeds_analyze_limit",
                f"Job selected {ingested} contents with analyze_limit={analyze_limit}.",
            )
        if pending != failed or analyzing:
            return (
                "analysis_not_drained",
                f"Job has pending={pending}, analyzing={analyzing} before audit completion.",
            )
        if completed + failed != ingested:
            return (
                "completed_analysis_count_mismatch",
                f"Job completed {completed} analyses for {ingested} selected contents.",
            )
        if authoritative_m3:
            audit_results = state.get("audit_results")
            if not isinstance(audit_results, list) or len(audit_results) != completed:
                return (
                    "completed_audit_result_missing",
                    "Completed audit result count does not match selected content membership.",
                )
            content_keys = {
                str(item.get("content_key") or "").strip()
                for item in audit_results
                if isinstance(item, dict)
            }
            if "" in content_keys or len(content_keys) != completed:
                return (
                    "completed_audit_result_missing",
                    "Completed audit results do not have a unique selected content identity.",
                )
            for item in audit_results:
                decision = str(item.get("decision") or "").lower()
                risk_level = str(item.get("risk_level") or "").lower()
                if is_pending_report_review(item):
                    continue
                if decision not in {"pass", "review", "reject"} or risk_level not in {
                    "none",
                    "low",
                    "medium",
                    "high",
                }:
                    return (
                        "completed_audit_result_invalid",
                        "Completed audit result has an invalid decision or risk level.",
                    )
        try:
            selection = self.execution_adapter.validate_selected_content_payloads(run.job_id)
            if snapshot.execution.crawl_mode == 'upload':
                from .upload_source import validate_selected_upload
                configuration = self.execution_adapter.verify_run_job(run)
                validate_selected_upload(configuration['upload_manifest'], *selection,
                                         results=state.get('audit_results'))
            if snapshot.execution.crawl_mode == 'detail':
                from backend.reporting.integration_source import validate_single_post_result
                configuration = self.execution_adapter.verify_run_job(run)
                memberships, refs = selection
                key = configuration['post_url'].rsplit('/', 1)[-1]
                if (len(memberships) != 1 or len(refs) != 1
                        or memberships[0]['platform'] != 'dy' or memberships[0]['content_key'] != key
                        or memberships[0]['analyze_status'] != 'completed'):
                    raise ValueError('single-post selection differs from frozen target')
                result = self.execution_adapter.audit_result_store.get_result(memberships[0]['audit_result_id'])
                validate_single_post_result(run.job_id, configuration, memberships[0], refs[0], result)
        except SelectedContentPayloadUnavailableError as exc:
            return SELECTED_CONTENT_PAYLOAD_UNAVAILABLE, str(exc)
        except Exception as exc:
            return (
                SELECTED_CONTENT_PAYLOAD_UNAVAILABLE,
                f"{SELECTED_CONTENT_PAYLOAD_UNAVAILABLE}: {exc}",
            )
        return None

    def _invalidate_job_for_account(
        self, run: InvestigationRun, error: CrawlerAccountAuthenticationRequiredError
    ) -> None:
        job_id = run.job_id
        if not job_id:
            resolver = getattr(self.execution_adapter, "job_id_for_run", None)
            if callable(resolver):
                job_id = resolver(run.id)
        if not job_id:
            return
        invalidator = getattr(
            self.execution_adapter,
            "invalidate_job_for_account",
            None,
        )
        if callable(invalidator):
            invalidator(job_id, str(error))

    def _lease(self, run: InvestigationRun) -> "_LeaseHeartbeat":
        return _LeaseHeartbeat(
            self.store,
            run.id,
            run.claim_token,
            interval_seconds=self.heartbeat_interval_seconds,
            lease_timeout_seconds=self.lease_timeout_seconds,
        )

    def _notify(
        self, event: str, run: InvestigationRun, detail: str
    ) -> None:
        if self.lifecycle_hook is not None:
            self.lifecycle_hook(event, run, detail)


class _LeaseHeartbeat(AbstractContextManager["_LeaseHeartbeat"]):
    """Keep the same execution through contention, within confirmed authority.

    The exact persisted heartbeat stamp identifies an attempt. A successful
    readback may confirm a lost COMMIT acknowledgement; an unconfirmed write
    never buys more time. Consumers retain this object across thread boundaries.
    """
    def __init__(
        self,
        store: InvestigationCreationStore,
        run_id: str,
        claim_token: str,
        *,
        interval_seconds: float,
        lease_timeout_seconds: float = 300,
    ) -> None:
        self.store = store
        self.run_id = run_id
        self.claim_token = claim_token
        self.interval_seconds = interval_seconds
        self.lease_timeout_seconds = lease_timeout_seconds
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread: threading.Thread | None = None
        self._deadline = time.monotonic() + lease_timeout_seconds
        self._last_stamp = ""
        self._context = None

    @property
    def deadline(self):
        return self._deadline

    def check(self):
        if (self._stop.is_set() or self._lost.is_set() or time.monotonic() >= self._deadline
                or (self._thread is not None and not self._thread.is_alive()
                    and not self._stop.is_set())):
            self._lost.set()
            raise LeaseLostError("Execution renewal authority is no longer confirmed")

    @staticmethod
    def _busy(exc):
        code = getattr(exc, "sqlite_errorcode", None)
        return (isinstance(exc, sqlite3.OperationalError) and type(code) is int
                and (code & 0xff) == sqlite3.SQLITE_BUSY)

    def _receipt(self):
        controller = (getattr(self, 'collection_wait_controller', None)
                      if getattr(self, 'collection_wait_enabled', True) else None)
        if controller is not None:
            from backend.audit_agent.collection_wait import RecoveryWaitExhausted
            try:
                return controller.read_retry(self.store.heartbeat_receipt,
                    self.run_id, self.claim_token, timeout=0, reason='execution_claim_read')
            except RecoveryWaitExhausted as exc:
                # Includes Worker checkpoints outside Runner: keep the bounded
                # recovery stop classification instead of reporting unknown work.
                raise RecoveryDeferred(exc.reason) from exc
            except sqlite3.Error as exc:
                self._lost.set()
                raise LeaseLostError("Cannot verify execution ownership") from exc
        while True:
            self.check()
            try:
                return self.store.heartbeat_receipt(self.run_id, self.claim_token,
                    timeout=max(.001, min(.2, self._deadline - time.monotonic())))
            except sqlite3.Error as exc:
                if not (self._busy(exc) and getattr(exc, "execution_claim_read_closed", False)):
                    self._lost.set()
                    raise LeaseLostError("Cannot verify execution ownership") from exc
                if self._stop.wait(.05):
                    raise LeaseLostError("Execution renewal stopped") from exc

    def checkpoint(self):
        self.check()
        if hasattr(self.store, "heartbeat_receipt"):
            owned = self._receipt() is not None
        else:
            owned = self.store.owns_claim(self.run_id, self.claim_token)
        if not owned:
            self._lost.set()
            raise LeaseLostError("Run fencing token is no longer current")
        self.check()

    assert_owned = checkpoint

    def checkpoint_once(self, *, timeout=.2):
        """One short ownership read for the serial authority RPC owner.

        BUSY leaves authority unchanged and is handed to that caller's bounded
        recovery protocol; it must not block the owner for the entire Run TTL.
        heartbeat_receipt closes its read connection before propagating errors.
        """
        self.check()
        try:
            owned = self.store.heartbeat_receipt(self.run_id, self.claim_token,
                timeout=max(.001, min(timeout, self._deadline - time.monotonic())))
        except sqlite3.Error as exc:
            if self._busy(exc) and getattr(exc, "execution_claim_read_closed", False):
                raise
            self._lost.set()
            raise LeaseLostError("Cannot verify execution ownership") from exc
        if owned is None:
            self._lost.set()
            raise LeaseLostError("Run fencing token is no longer current")
        self.check()

    def __enter__(self):
        if hasattr(self.store, "heartbeat_receipt"):
            prior = self._receipt()
            if prior is None:
                self._lost.set()
                raise LeaseLostError("Run lease ownership was lost")
            if prior:
                self._last_stamp = prior
                remaining = self.lease_timeout_seconds - (
                    self.store.clock() - datetime.fromisoformat(prior)).total_seconds()
                self._deadline = min(self._deadline, time.monotonic() + remaining)
        self._renew()
        from .execution_health import health_context
        self._context = health_context(self)
        self._context.__enter__()
        self._thread = threading.Thread(target=self._run,
            name=f"m3-heartbeat-{self.run_id[-8:]}", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self.assert_owned()
        finally:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=1)
            if self._context is not None:
                self._context.__exit__(exc_type, exc_value, traceback)

    def _renew(self):
        self.check()
        started = time.monotonic()
        if not hasattr(self.store, "heartbeat_attempt"):
            if not self.store.heartbeat(self.run_id, self.claim_token):
                self._lost.set()
                raise LeaseLostError("Run lease ownership was lost")
            self.check()
            self._deadline = started + self.lease_timeout_seconds
            return
        stamp = self.store._now_text()
        if self._last_stamp and stamp <= self._last_stamp:
            stamp = (datetime.fromisoformat(self._last_stamp) + timedelta(microseconds=1)).isoformat()
        self._last_stamp = stamp
        delay = .05
        while True:
            self.check()
            try:
                owned = self.store.heartbeat_attempt(self.run_id, self.claim_token, stamp,
                    timeout=max(.001, min(.2, self._deadline - time.monotonic())))
            except Exception as exc:
                if self._busy(exc) and getattr(exc, "heartbeat_rolled_back", False):
                    # Only a proven rollback can repeat this exact write.
                    if self._stop.wait(delay):
                        return
                    delay = min(.5, delay * 2)
                    continue
                # Unknown COMMIT: inspect this attempt, never blindly reissue it.
                if self._receipt() != stamp:
                    self._lost.set()
                    raise LeaseLostError("Execution renewal result is unknown") from exc
                owned = True
            if not owned:
                self._lost.set()
                raise LeaseLostError("Run lease ownership was lost")
            # Late success cannot revive a deadline already crossed or a stop.
            self.check()
            self._deadline = started + self.lease_timeout_seconds
            return

    def _run(self):
        try:
            while not self._stop.wait(min(self.interval_seconds,
                    max(.01, (self._deadline - time.monotonic()) / 3))):
                self._renew()
        except BaseException as exc:
            self._lost.set()
            cause = exc.__cause__ or exc
            code = getattr(cause, "sqlite_errorcode", None)
            logger.warning("Execution heartbeat stopped; new work is fenced "
                "exception_class=%s sqlite_code=%s expired=%s rollback_confirmed=%s",
                type(exc).__name__, code if type(code) is int else None,
                time.monotonic() >= self._deadline,
                bool(getattr(cause, "heartbeat_rolled_back", False)))


def build_worker() -> InvestigationWorker:
    from backend.audit_agent.crawler_account_store import crawler_account_store

    store = InvestigationCreationStore(account_db=crawler_account_store.db_path)
    return InvestigationWorker(
        store,
        execution_adapter=AuditPipelineExecutionAdapter(),
        report_adapter=R31ReportAdapter(),
        session_adapter=ProductSessionAdapter(HermesInvestigationAgentService()),
    )


def _serve_process(poll_seconds, stop_event):
    import signal
    from types import SimpleNamespace

    # Service-manager group signals must drain the same way as parent-only ones.
    # Never acquire multiprocessing Event locks from a signal handler: the
    # interrupted thread may already hold that same non-reentrant lock.
    signalled = [False]
    def request_stop(*_):
        signalled[0] = True
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_stop)
    logging.basicConfig(level=logging.INFO)
    build_worker().run_forever(
        poll_seconds=poll_seconds,
        stop_event=SimpleNamespace(is_set=lambda: signalled[0] or stop_event.is_set()),
    )


def supervise_workers(count, poll_seconds):
    import multiprocessing
    import signal

    context = multiprocessing.get_context("spawn")
    stopped = context.Event()
    signalled = [False]
    def request_stop(*_):
        signalled[0] = True
    prior = {sig: signal.signal(sig, request_stop)
             for sig in (signal.SIGINT, signal.SIGTERM)}
    children = []

    def spawn():
        process = context.Process(target=_serve_process, args=(poll_seconds, stopped))
        process.start()
        return process

    try:
        children = [spawn() for _ in range(count)]
        while not signalled[0] and not stopped.wait(0.5):
            for index, process in enumerate(children):
                if not process.is_alive():
                    process.join()
                    logger.warning("Task worker exited (%s); replacing process", process.exitcode)
                    children[index] = spawn()
    finally:
        stopped.set()
        # Drain accepted work. Forced service-manager termination is protected
        # separately by inherited task/account/capacity file descriptors.
        for process in children:
            process.join()
        for sig, handler in prior.items():
            signal.signal(sig, handler)


def main() -> None:
    from backend.audit_agent.config import settings
    parser = argparse.ArgumentParser(description="Durable multi-user task worker")
    parser.add_argument("--once", action="store_true", help="process at most one task")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--workers", type=int, default=None)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.once:
        build_worker().run_once()
    else:
        count = args.workers if args.workers is not None else (
            settings.task_worker_processes if settings.app_auth_mode == "required" else 1
        )
        if count < 1:
            parser.error("--workers must be positive")
        supervise_workers(count, args.poll_seconds)


if __name__ == "__main__":
    main()
