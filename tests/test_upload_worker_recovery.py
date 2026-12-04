"""Expired upload claims reach the existing analysis continuation command."""
from datetime import timedelta

import pytest

from test_investigation_creation_conversation import creation_stack
from test_upload_worker_contract import prepared


@pytest.mark.parametrize('control', [None, 'analysis_paused', 'analysis_stop_requested', 'stop_all_requested'])
def test_reclaimed_upload_lease_resumes_zero_members_without_crawler(creation_stack, monkeypatch, control):
    app, run, adapter, worker = prepared(creation_stack, count=2)
    job_id = adapter.ensure_job(run)
    run = app.store.bind_job(run.id, run.claim_token, job_id)
    run = app.store.mark_pipeline_started(run.id, run.claim_token)
    adapter.job_store.update(job_id, status='running', analysis_status='running')
    if control:
        adapter.job_store.update_control(job_id, **{control: True})
    now = app.store.clock()
    app.store.clock = lambda: now + timedelta(seconds=600)
    reclaimed = app.store.claim_next('replacement', lease_timeout_seconds=300)
    assert reclaimed.recovery_required and reclaimed.claim_token != run.claim_token
    assert worker._upload_recovery_enabled(reclaimed)
    assert not worker._collection_recovery_enabled(reclaimed)
    calls = []
    monkeypatch.setattr(adapter, 'run_pipeline', lambda job, config: calls.append((job, config)))
    outcome = worker._recover_execution(reclaimed)
    if control:
        assert outcome.error_code == "audit_job_stopped"
        assert calls == []
        assert adapter.job_store.control(job_id)[control]
    else:
        assert len(calls) == 1
        assert calls[0][0] == job_id
        assert calls[0][1]['_resume_action'] == 'resume_analysis'
        assert calls[0][1]['_authoritative_m3_contract']
