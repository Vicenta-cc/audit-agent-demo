"""A reclaimed real Run reaches durable upload analysis without replaying success."""
from datetime import timedelta
from pathlib import Path

import pytest

from backend.audit_agent import pipeline as module
from test_investigation_creation_conversation import creation_stack
from test_upload_worker_contract import prepared, ingest_complete


@pytest.mark.parametrize('captured', [False, True])
@pytest.mark.parametrize('control', [None, 'analysis_paused', 'analysis_stop_requested'])
def test_expired_upload_worker_reaches_real_pipeline_and_completion(creation_stack, tmp_path, monkeypatch, captured, control):
    app, run, adapter, worker = prepared(creation_stack, count=2)
    if captured:
        run, manifest = ingest_complete(app, run, adapter, tmp_path, failed=1)
        adapter.ingestion_store.mark_content_status('local', manifest['assets'][0]['id'], 'analyzing', task_id=run.job_id)
        completed_before = adapter.audit_result_store.list_results(job_id=run.job_id)['items']
    else:
        job = adapter.ensure_job(run)
        run = app.store.bind_job(run.id, run.claim_token, job)
        manifest = run.confirmed_configuration['execution']['upload_manifest']
        completed_before = []
    run = app.store.mark_pipeline_started(run.id, run.claim_token)
    adapter.job_store.update(run.job_id, status='analysis_running', analysis_status='running', crawl_status='skipped')
    if control:
        adapter.job_store.update_control(run.job_id, **{control: True})
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path / 'outputs')
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    adapter.pipeline_factory = module.AuditPipeline
    calls = []
    def audit(self, subject):
        calls.append(subject.note_id)
        assert len(subject.local_image_paths) == 1
        assert Path(subject.local_image_paths[0]).is_file()
        return dict(note_id=subject.note_id, title=subject.title, platform='local', summary='checked',
                    risk_level='none', decision='pass', evidence=[], comments=[], categories=[])
    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject_with_capacity', audit)
    monkeypatch.setattr(worker, '_finish_report', lambda value, **kwargs: value)
    now = app.store.clock()
    app.store.clock = lambda: now + timedelta(seconds=600)
    outcome = worker.run_once()
    if control:
        from backend.audit_agent.job_state import available_job_actions
        assert outcome.error_code == 'audit_job_stopped'
        assert calls == []
        state = adapter.get_job_state(run.job_id)
        assert available_job_actions(adapter.job_store.get(run.job_id), state['task_stats'])['resume_analysis']
        app.store.enqueue_local_resume(run.job_id, action='resume_analysis', request_key='continue-upload', owner=run.owner_principal)
        outcome = worker.run_once()
    assert outcome.status == 'REPORT_GENERATING', (outcome.status, outcome.error_code, outcome.error_message)
    assert worker._completion_gate_failure(outcome) is None
    assert calls == [a['id'] for a in manifest['assets'][:1 if captured else 2]]
    results = adapter.audit_result_store.list_results(job_id=run.job_id)['items']
    assert len(results) == 2
    if captured:
        assert next(r for r in results if r['id'] == completed_before[0]['id']) == completed_before[0]
