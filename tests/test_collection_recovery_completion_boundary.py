"""Completion evidence survives process death and post-pipeline waiting."""
import json
import os
import traceback
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, AUTH, SUCCESS
from backend.audit_agent import pipeline as module
from backend.audit_agent.collection_recovery_reporting import read_recovery_summary
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.job_store import JobStore
from backend.audit_agent.ingestion import IngestionStore, AuditResultStore
from backend.reporting.integration_source import CanonicalReportSource


@pytest.mark.parametrize('action', ['resume_analysis', 'finish_collection', 'missing_reader'])
def test_analysis_resume_after_real_process_death_refreshes_durable_evidence(setup, tmp_path, monkeypatch, action):
    from tests.test_ordinary_recovery_pipeline import test_full_run_marked_admission_uses_recovery_factory_without_preleasing
    from backend.task_admission.execution import execution_context
    s = setup
    original_update = JobStore.update
    def stop_and_crash(jobs, job_id, **fields):
        original_update(jobs, job_id, **fields)
        if fields.get('status') == 'analysis_running' and fields.get('crawl_status') == 'completed':
            jobs.update_control(job_id, analysis_stop_requested=True)
        if fields.get('status') == 'analysis_stopped':
            os._exit(73)
    monkeypatch.setattr(JobStore, 'update', stop_and_crash)
    original_reconcile = s.runner.reconcile
    first = [True]
    def recover_then_reconcile(**kwargs):
        if first.pop() if first else False:
            s.runner.read('recovered-before-stop', 'search', {'keyword': 'offline'}, producer(s, [AUTH, SUCCESS]))
        return original_reconcile(**kwargs)
    monkeypatch.setattr(s.runner, 'reconcile', recover_then_reconcile)
    pid = os.fork()
    if pid == 0:
        try:
            test_full_run_marked_admission_uses_recovery_factory_without_preleasing(
                s, tmp_path, monkeypatch, 'select', verification=False)
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        os._exit(2)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73
    monkeypatch.setattr(JobStore, 'update', original_update)
    jobs = JobStore(tmp_path/'jobs.sqlite3')
    stopped = jobs.get('job-rot')
    assert stopped['status'] == 'analysis_stopped'
    assert 'collection_recovery' not in stopped['control']
    assert s.recovery.snapshot()['auth_failures'] == 1
    if action == 'finish_collection':
        stale = read_recovery_summary(s.recovery, jobs, check=s.health.checkpoint)
        jobs.update_control('job-rot', collection_recovery=stale, collection_finalized=True)
        jobs.update('job-rot', crawl_status='stopped')
        s.recovery.wait('waiting-after-pipeline', event='begin', now_ms=0, reason='pending')
        s.recovery.wait('wait-end', event='checkpoint', now_ms=3600000, reason='pending')
        assert stale['wait_used_ms'] == 0
    monkeypatch.setattr(module, 'job_store', jobs)
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path/'outputs')
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id = 'job-rot'
    p.ingestion = IngestionStore(tmp_path/'ingestion.sqlite3')
    p.audit_results = AuditResultStore(tmp_path/'ingestion.sqlite3')
    p._execution_health = s.health
    p.qwen = SimpleNamespace(provider_failure='')
    p.authoritative_m3 = False
    if action != 'missing_reader':
        p._collection_recovery_summary_reader = lambda: read_recovery_summary(s.recovery, jobs, check=s.health.checkpoint)
    with execution_context(s.admission, 'run', 'claim'):
        if action == 'missing_reader':
            with pytest.raises(RecoveryDeferred) as deferred:
                p.resume_pending_analysis(analyze_limit=2)
            assert deferred.value.reason == 'recovery_summary_reconciliation_required'
            assert jobs.get('job-rot')['status'] not in {'completed', 'failed'}
            return
        p.resume_pending_analysis(analyze_limit=2)
    final = jobs.get('job-rot')
    public = CanonicalReportSource(jobs.db_path, tmp_path/'outputs').collection_recovery('job-rot')
    assert final['status'] == 'completed'
    assert final['control']['collection_recovery']['auth_failures'] == 1
    assert public == [final['control']['collection_recovery']]
    if action == 'finish_collection':
        assert public[0]['wait_used_ms'] == 3600000
        assert 'wait_budget_exhausted' in public[0]['stop_reasons']


from test_collection_recovery_control_api import control_stack
from test_geographic_runtime_pipeline import confirmed
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content


@pytest.mark.parametrize('action', ['resume_analysis', 'finish_collection'])
@pytest.mark.parametrize('revocation', ['original_account', 'task', 'user'])
def test_nonempty_analysis_batch_uses_task_authority_with_original_resource_retained(
        control_stack, confirmed, tmp_path, monkeypatch, action, revocation):
    from backend.task_admission.execution import execution_context
    from backend.investigation_creation.execution_health import current_health
    s = control_stack
    s.api(action)
    run = s.store.claim_next('nonempty-analysis')
    # Exercise a legitimate context that still retains A. Scheduler metadata
    # selection can clear this field; the batch contract must not depend on it.
    with s.store.admission.connect() as db:
        db.execute('UPDATE task_admissions SET resource_account_id=? WHERE task_id=?',
            (s.accounts.ids[0], run.id))
    s.store.admission.start(run.id, run.claim_token)
    ingestion = IngestionStore(tmp_path/'control-ingestion.sqlite3')
    raw = tmp_path/'pending.json'
    raw.write_text(json.dumps({'item': {'aweme_id': 'offline-2', 'desc': 'offline evidence'}, 'comments': []}))
    with ingestion._connect() as db:
        # control_stack's synthetic completed row has no audit result; it only
        # establishes the API gate. Do not let it consume this real drain's
        # frozen one-item geographic analysis budget.
        db.execute("UPDATE task_contents SET analyze_status='skipped' WHERE task_id=? AND content_id=1", (s.job,))
        db.execute('UPDATE task_contents SET raw_item_path=? WHERE task_id=? AND content_id=2', (str(raw), s.job))
    assert len(ingestion.pending_for_task(s.job)) == 1
    s.jobs.update(s.job, crawl_status='completed' if action == 'resume_analysis' else 'stopped')
    monkeypatch.setattr(module, 'job_store', s.jobs)
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'required')
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path/'outputs')
    analyzed, batches = [], []
    original_pending = ingestion.pending_for_task
    def pending(*args, **kwargs):
        refs = original_pending(*args, **kwargs)
        batches.append(len(refs))
        if revocation == 'task':
            with s.store.admission.connect() as db:
                db.execute("UPDATE task_admissions SET decision='CANCELLED' WHERE task_id=?", (run.id,))
        elif revocation == 'user':
            with s.auth._connect() as db:
                db.execute("UPDATE app_users SET status='disabled' WHERE id=?", (s.owner.id,))
        return refs
    ingestion.pending_for_task = pending
    def real_analysis(job_id, configuration):
        p = module.AuditPipeline.__new__(module.AuditPipeline)
        p.job_id, p.ingestion = job_id, ingestion
        p.audit_results = AuditResultStore(ingestion.db_path)
        p._execution_health = current_health()
        assert p._execution_health.claim_token == run.claim_token
        p.qwen = SimpleNamespace(provider_failure='')
        p.authoritative_m3 = False
        # The geo fixture retains its actual verified Run/Job configuration.
        p._m3_snapshot_validator = (lambda: confirmed[0].verify_run_job(run)) if s.protocol == 2 else lambda: None
        p._resume_source_root = lambda job: tmp_path/'outputs'/job_id
        p._analysis_media_scope = lambda: 'all'
        p._build_subjects = lambda *args, **kwargs: [SimpleNamespace(note_id='offline-2')]
        p._should_analyze_subject = lambda subject: True
        def analyze(subject):
            analyzed.append(subject.note_id)
            return {'note_id': subject.note_id, 'decision': 'pass', 'risk_level': 'none', 'findings': []}
        p._analyze_subject = analyze
        from test_collection_recovery_reporting import ledger
        from backend.audit_agent.collection_recovery_reporting import summarize_recovery
        p._collection_recovery_summary_reader = lambda: summarize_recovery(ledger())
        p.resume_pending_analysis(analyze_limit=3, analysis_batch_size=1, preserve_control=True)
    s.execution.run_pipeline = real_analysis
    s.execution.refresh_collection_recovery_summary = lambda run: None
    if revocation == 'original_account':
        s.auth.unregister_crawler_account(s.accounts.ids[0])
    command = s.store.take_local_resume(run.id, run.claim_token, include_started=True)
    with execution_context(s.store.admission, run.id, run.claim_token):
        s.worker._execute_local_resume(run, command)
    assert batches == [1]
    job = s.jobs.get(s.job)
    if revocation == 'original_account':
        assert analyzed == ['offline-2'], job.get('error')
        assert ingestion.stats_for_task(s.job)['completed_analysis_count'] == 1
        assert job['status'] == 'completed', job.get('error')
    else:
        assert analyzed == []
        assert job['status'] == 'failed'
        assert ingestion.stats_for_task(s.job)['queued_analysis_count'] == 1


def test_unmarked_analysis_keeps_original_account_authority(pool_setup, monkeypatch):
    from backend.task_admission.execution import execution_context
    from backend.task_admission.store import AdmissionError
    s = pool_setup
    s.auth.unregister_crawler_account(s.ids[0])
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'required')
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id = 'job'
    p._execution_health = s.health
    with execution_context(s.admission, 'run', 'claim'), pytest.raises(AdmissionError) as error:
        p.resume_pending_analysis()
    assert error.value.code == 'CRAWLER_ACCOUNT_FORBIDDEN'
