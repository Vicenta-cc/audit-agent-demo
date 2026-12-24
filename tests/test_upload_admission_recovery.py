"""Authenticated API recovery through the real scheduler, upload pipeline and report runtime."""
import pytest
from fastapi import BackgroundTasks, HTTPException

from backend import main
from backend.application_auth.store import AuthStore
from backend.audit_agent import pipeline as module
from backend.investigation_creation.adapters import R31ReportAdapter
from backend.investigation_creation.principal import Principal
from backend.reporting.runtime import R31ReportRuntime
from backend.reporting.store import ReportStore
from backend.reporting.unified_graph import UnifiedAuditReportGraph
from backend.task_admission.execution import execution_lock, execution_context
from backend.task_admission.store import AdmissionStore
from test_investigation_creation_conversation import creation_stack
from test_investigation_creation_m3 import FakeSessionAdapter
from test_upload_worker_contract import prepared, ingest_complete


def authenticated(app, run, adapter, worker, tmp_path, monkeypatch):
    auth = AuthStore(tmp_path / 'auth.sqlite3')
    user = auth.create_user(username='upload-recovery', password='offline-password-1234', role='admin')
    with auth._connect() as db:
        db.execute('UPDATE app_users SET id=? WHERE id=?', (run.owner_principal, user['id']))
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'required')
    monkeypatch.setattr(module.settings, 'app_auth_db', auth.db_path)
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path / 'outputs')
    monkeypatch.setattr(module.settings, 'data_dir', tmp_path / 'data')
    app.store.admission = AdmissionStore(app.store.db_path, auth_db=auth.db_path, enabled=True)
    app.store.admission.enqueue(owner=run.owner_principal, task_id=run.id, kind='investigation',
        key='original', payload=run.confirmed_configuration['execution'], job_id=run.job_id)
    monkeypatch.setattr(main, 'investigation_creation_store', app.store)
    monkeypatch.setattr(main, 'job_store', adapter.job_store)
    monkeypatch.setattr(main, 'ingestion_store', adapter.ingestion_store)
    monkeypatch.setattr(main, 'enrich_job', lambda value: value)
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    reports = ReportStore(adapter.job_store.db_path)
    runtime = R31ReportRuntime(reports, graph_factory=lambda **kw: UnifiedAuditReportGraph(
        **(kw | {'model_client': object(), 'checkpoint_path': tmp_path / 'checkpoint.sqlite3'})))
    worker.report_adapter = R31ReportAdapter(store=reports, runtime=runtime)
    worker.session_adapter = FakeSessionAdapter()
    return reports


def control(run, key='resume', **kwargs):
    return main.control_job(run.job_id, main.JobControlRequest(action='resume_analysis', **kwargs),
        BackgroundTasks(), Principal(run.owner_principal), idempotency_key=key)


@pytest.mark.parametrize('partial', [False, True], ids=['before-staging', 'after-first-result'])
def test_authenticated_upload_resume_uses_worker_and_preserves_success(creation_stack, tmp_path, monkeypatch, partial):
    app, run, adapter, worker = prepared(creation_stack, count=2)
    job_id = adapter.ensure_job(run)
    run = app.store.bind_job(run.id, run.claim_token, job_id)
    reports = authenticated(app, run, adapter, worker, tmp_path, monkeypatch)
    calls = []
    def audit(pipeline, subject):
        calls.append(subject.note_id)
        if partial and len(calls) == 1:
            adapter.job_store.update_control(job_id, analysis_paused=True)
        return dict(note_id=subject.note_id, title=subject.title, author={}, summary='ok',
                    decision='pass', risk_level='none', comments=[])
    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject_with_capacity', audit)
    if partial:
        app.store.admission.start(run.id, run.claim_token)
        with execution_context(app.store.admission, run.id, run.claim_token):
            adapter.run_pipeline(job_id, adapter.verify_run_job(run) | {'_authoritative_m3_contract': True})
        assert len(calls) == 1
    adapter.job_store.update(job_id, status='analysis_paused', analysis_status='paused', crawl_status='skipped')
    adapter.job_store.update_control(job_id, analysis_paused=True)
    app.store.mark_interrupted(run.id, run.claim_token, error_code='audit_job_stopped', error_message='paused')
    app.store.admission.hold(run.id, 'audit_job_stopped')
    revision = adapter.job_store.get(job_id)['current_audit_config_revision_id']
    with pytest.raises(HTTPException) as changed_count:
        control(run, 'changed-count', analyze_limit=3)
    assert '分析数量' in str(changed_count.value.detail)
    assert control(run)['recovery_status'] == 'queued'
    assert control(run)['recovery_status'] == 'queued'
    with pytest.raises(HTTPException):
        main.control_job(job_id, main.JobControlRequest(action='resume_analysis'), BackgroundTasks(),
            Principal('another-owner'), idempotency_key='foreign')
    with execution_lock(app.store.db_path, run.id) as locked:
        assert locked
        assert worker.run_once() is None
    assert adapter.job_store.get(job_id)['control']['analysis_paused']
    worker.run_once()
    final = app.store.get_run_for_worker(run.id)
    assert final.status.value == 'PUBLISHED', (final.status, final.error_code, final.error_message)
    assert calls == [a['id'] for a in run.confirmed_configuration['execution']['upload_manifest']['assets']]
    assert adapter.ingestion_store.stats_for_task(job_id)['completed_analysis_count'] == 2
    assert adapter.job_store.get(job_id)['current_audit_config_revision_id'] == revision
    assert reports.get_version(final.report_version_id)['status'] == 'published'
    assert worker.run_once() is None


@pytest.mark.parametrize('undrained', [False, 'queued', 'failed'],
                         ids=['publish', 'reject-pending-audit', 'reject-all-failed'])
def test_upload_report_retry_endpoint_publishes_same_generation_after_freeze_failure(creation_stack, tmp_path, monkeypatch, undrained):
    app, run, adapter, worker = prepared(creation_stack, count=1)
    run, _ = ingest_complete(app, run, adapter, tmp_path)
    reports = authenticated(app, run, adapter, worker, tmp_path, monkeypatch)
    with app.store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET quota_policy='report_v1',charge_state='LEGACY',collection_phase='UNKNOWN'")
    original = UnifiedAuditReportGraph._freeze_source_snapshot
    failed = []
    def fail_once(graph, state):
        if not failed:
            failed.append(True)
            raise RuntimeError('temporary snapshot storage failure')
        return original(graph, state)
    monkeypatch.setattr(UnifiedAuditReportGraph, '_freeze_source_snapshot', fail_once)
    # Resume classification of the already persisted audit results under scheduler admission.
    with app.store._connect() as db:
        db.execute("UPDATE investigation_runs SET status='RUNNING',recovery_required=1,claim_token='',heartbeat_at='' WHERE id=?", (run.id,))
    worker.run_once()
    assert failed
    row = app.store.admission.for_task(run.id)
    assert row['reason'] == 'report_generation_failed', row
    binding = app.store.get_report_binding(run.id)
    assert binding.r31_run_id and binding.report_version_id
    assert adapter.job_store.get(run.job_id)['status'] == 'stopped'
    if undrained:
        with adapter.ingestion_store._connect() as db:
            db.execute("UPDATE task_contents SET analyze_status=? WHERE task_id=?", (undrained, run.job_id))
    response = main.retry_admitted_report(run.id, Principal(run.owner_principal), idempotency_key='retry-report')
    assert response['task_id'] == run.id
    worker.run_once()
    final = app.store.get_run_for_worker(run.id)
    if undrained:
        assert final.status.value == 'FAILED'
        assert reports.get_version(binding.report_version_id)['status'] != 'published'
        assert adapter.job_store.get(run.job_id)['status'] == 'stopped'
        return
    assert final.status.value == 'PUBLISHED', (final.status, final.error_code, final.error_message)
    assert final.report_version_id == binding.report_version_id
    assert reports.get_version(final.report_version_id)['status'] == 'published'
    assert app.store.get_report_binding(run.id).r31_run_id == binding.r31_run_id


@pytest.fixture
def paused_upload(creation_stack, tmp_path, monkeypatch):
    app, run, adapter, worker = prepared(creation_stack, count=2)
    run = app.store.bind_job(run.id, run.claim_token, adapter.ensure_job(run))
    authenticated(app, run, adapter, worker, tmp_path, monkeypatch)
    adapter.job_store.update(run.job_id, status='analysis_paused', analysis_status='paused', crawl_status='skipped')
    adapter.job_store.update_control(run.job_id, analysis_paused=True)
    app.store.mark_interrupted(run.id, run.claim_token, error_code='audit_job_stopped', error_message='paused')
    app.store.admission.hold(run.id, 'audit_job_stopped')
    return app, run, adapter, worker


@pytest.mark.parametrize('field', ['upload_manifest', 'platform'])
def test_upload_resume_rejects_changed_admission_payload(paused_upload, field):
    import json
    app, run, adapter, worker = paused_upload
    with app.store.admission.connect() as db:
        payload = json.loads(app.store.admission.for_task(run.id)['payload_json'])
        payload[field] = {} if field == 'upload_manifest' else 'xhs'
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), run.id))
    with pytest.raises(HTTPException) as error:
        control(run)
    assert error.value.status_code == 409
    assert adapter.job_store.get(run.job_id)['control']['analysis_paused']


@pytest.mark.parametrize('damage', ['cancelled', 'disabled', 'payload'])
def test_upload_prepare_rechecks_admission_before_clearing_pause(paused_upload, damage):
    import json
    from backend.investigation_creation.errors import LeaseLostError
    from backend.task_admission.store import AdmissionError
    app, run, adapter, worker = paused_upload
    control(run)
    claimed = app.store.claim_next('prepare-check', task_id=run.id)
    app.store.admission.start(run.id, claimed.claim_token)
    with app.store.admission.connect() as db:
        if damage == 'cancelled':
            db.execute("UPDATE task_admissions SET decision='CANCELLED' WHERE task_id=?", (run.id,))
        elif damage == 'disabled':
            db.execute("UPDATE admission_auth.app_users SET status='disabled' WHERE id=?", (run.owner_principal,))
        else:
            payload = json.loads(app.store.admission.for_task(run.id)['payload_json'])
            payload['platform'] = 'xhs'
            db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), run.id))
    with pytest.raises((LeaseLostError, AdmissionError)):
        app.store.take_local_resume(run.id, claimed.claim_token, start=True,
            prepare=lambda: adapter.job_store.update_control(run.job_id, analysis_paused=False))
    assert adapter.job_store.get(run.job_id)['control']['analysis_paused']


def test_cancel_queued_upload_resume_never_stages(paused_upload, monkeypatch):
    app, run, adapter, worker = paused_upload
    control(run)
    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject_with_capacity',
                        lambda *a: pytest.fail('cancelled upload was analyzed'))
    main.control_job(run.job_id, main.JobControlRequest(action='stop_all'), BackgroundTasks(),
                     Principal(run.owner_principal), idempotency_key='cancel')
    worker.run_once()
    assert adapter.ingestion_store.stats_for_task(run.job_id)['completed_analysis_count'] == 0
    assert app.store.admission.for_task(run.id)['state'] == 'RELEASED'


@pytest.mark.parametrize(('failure_node', 'remove_raw'), [
    ('_draft_pass_report', True),
    ('_freeze_source_snapshot', False),
    ('_freeze_source_snapshot', True),
], ids=['after-freeze-without-raw', 'before-checkpoint', 'before-checkpoint-without-raw'])
def test_frozen_report_retry_does_not_require_live_raw_files(
        creation_stack, tmp_path, monkeypatch, failure_node, remove_raw):
    from pathlib import Path
    app, run, adapter, worker = prepared(creation_stack, count=1)
    run, _ = ingest_complete(app, run, adapter, tmp_path)
    reports = authenticated(app, run, adapter, worker, tmp_path, monkeypatch)
    with app.store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET quota_policy='report_v1',charge_state='LEGACY',collection_phase='UNKNOWN'")
    original = getattr(UnifiedAuditReportGraph, failure_node)
    failed = []
    def fail_once(graph, state):
        if not failed:
            if failure_node == '_freeze_source_snapshot':
                original(graph, state)
            failed.append(True)
            raise RuntimeError('temporary report node failure')
        return original(graph, state)
    monkeypatch.setattr(UnifiedAuditReportGraph, failure_node, fail_once)
    with app.store._connect() as db:
        db.execute("UPDATE investigation_runs SET status='RUNNING',recovery_required=1,claim_token='',heartbeat_at='' WHERE id=?", (run.id,))
    worker.run_once()
    binding = app.store.get_report_binding(run.id)
    assert failed and reports.get_source_snapshot(binding.report_version_id)
    frozen_source = reports.get_source_snapshot(binding.report_version_id)
    frozen_payloads = reports.list_snapshot_payloads(binding.report_version_id)
    assert app.store.admission.for_task(run.id)['reason'] == 'report_generation_failed'
    memberships = adapter.ingestion_store.selection_membership_for_task(run.job_id)
    if remove_raw:
        for member in memberships:
            Path(member['raw_item_path']).unlink()
    main.retry_admitted_report(run.id, Principal(run.owner_principal), idempotency_key='retry-frozen-report')
    worker.run_once()
    final = app.store.get_run_for_worker(run.id)
    assert final.status.value == 'PUBLISHED', (final.status, final.error_code, final.error_message)
    assert final.report_version_id == binding.report_version_id
    assert app.store.get_report_binding(run.id).r31_run_id == binding.r31_run_id
    assert reports.get_version(final.report_version_id)['status'] == 'published'
    assert reports.get_source_snapshot(final.report_version_id) == frozen_source
    assert reports.list_snapshot_payloads(final.report_version_id) == frozen_payloads
