"""Review regressions: private DBs, fake transports, real process crash boundaries."""
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.collection_recovery_reporting import summarize_recovery
from backend.audit_agent.pipeline import AuditPipeline
from backend.audit_agent.job_store import JobStore
from backend.investigation_creation.contracts import RunStatus
from backend.investigation_creation.worker import InvestigationWorker
from tests.test_collection_recovery_reporting import ledger
from test_geographic_unified_recovery import (
    make_geo, Producer, recovery_setup, confirmed, creation_stack, content, pool_setup,
)


@pytest.mark.parametrize('protocol', [1, 2])
def test_report_takeover_reaches_existing_receipt_lookup_without_generation(pool_setup, protocol):
    s = pool_setup
    payload = dict(platform='dy', crawl_mode='search', collection_recovery_protocol=protocol)
    if protocol == 2:
        payload['geographic_plan'] = {'plan_digest': 'offline'}
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(payload),))
        db.execute("UPDATE investigation_runs SET status='REPORT_GENERATING'")
    s.auth.unregister_crawler_account(s.ids[0])
    run = SimpleNamespace(id='run', claim_token='claim', status=RunStatus.REPORT_GENERATING)
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker.store = SimpleNamespace(admission=s.admission, claim_next=lambda *args, **kwargs: run)
    worker.worker_id, worker.lease_timeout_seconds = 'replacement', 300
    calls = []
    worker._finish_report = lambda run, allow_generation: calls.append(allow_generation) or run
    assert worker._run_once() is run and calls == [False]
    with pytest.raises(Exception) as error:
        s.admission.start('run', 'stale')
    assert error.value.code == 'EXECUTION_FENCED'
    with s.admission.connect() as db:
        db.execute("UPDATE task_admissions SET decision='CANCELLED'")
    with pytest.raises(Exception) as error:
        s.admission.start('run', 'claim')
    assert error.value.code == 'TASK_CANCELLED'


def bound_pipeline(s, geo):
    # Keep the fixture's real claim check behind the current health interface.
    s.health.checkpoint_once = lambda **kwargs: s.health.checkpoint()
    plan = geo.bridge.plan
    s.recovery.bind_work('report-contract', work_id='geographic-contract', descriptor={'contract': {
        'geographic_execution_id': plan['execution_id'], 'plan_digest': plan['plan_digest']}})
    pipeline = AuditPipeline.__new__(AuditPipeline)
    pipeline._collection_recovery_runner = s.runner
    pipeline._geographic_recovery_enabled = True
    pipeline._collection_recovery_geographic = None
    pipeline._execution_health = s.health
    binding, runtime = plan['binding'], plan['runtime_binding']
    pipeline._collection_recovery_binding = dict(owner=binding['owner'], session_id=binding['session'],
        draft_id=binding['draft'], revision=binding['revision'], run_id=runtime['run_id'],
        job_id=runtime['job_id'], config_hash=runtime['config_hash'], p2_digest=runtime['p2_plan_digest'])
    return pipeline


def test_early_summary_reads_durable_degradation_without_constructing_new_executor(make_geo):
    s, make = make_geo
    geo, _ = make(Producer(search_failures=2))
    geo.run()
    pipeline = bound_pipeline(s, geo)
    jobs = JobStore(geo.store.path)
    early = pipeline._collection_recovery_summary(jobs)
    assert early['continuity']['degraded_sessions'] == 1
    pipeline._collection_recovery_geographic = geo.execution.snapshot()
    assert pipeline._collection_recovery_summary(jobs) == early
    assert early['auth_failures'] == 2


def test_missing_or_mismatched_geographic_snapshot_cannot_be_zero_degradation(make_geo, tmp_path):
    s, make = make_geo
    geo, _ = make(Producer())
    pipeline = bound_pipeline(s, geo)
    pipeline._collection_recovery_binding['job_id'] = 'different-job'
    with pytest.raises(RecoveryDeferred) as error:
        pipeline._collection_recovery_summary(JobStore(geo.store.path))
    assert error.value.reason == 'geographic_summary_reconciliation_required'
    pipeline._collection_recovery_binding['job_id'] = geo.bridge.plan['runtime_binding']['job_id']
    with pytest.raises(RecoveryDeferred):
        pipeline._collection_recovery_summary(JobStore(tmp_path/'missing.sqlite3'))


@pytest.mark.parametrize('crash', ['before_commit', 'after_commit'])
def test_completed_and_summary_are_atomic_across_independent_process_death(tmp_path, crash):
    jobs = JobStore(tmp_path/'jobs.sqlite3')
    jobs.create(job_id='job')
    jobs.update('job', status='running')
    jobs.update_control('job', stop_all_requested=True, crawl_epoch=9)
    summary = summarize_recovery(ledger())
    script = '''import json,os,sys
from pathlib import Path
from backend.audit_agent.job_store import JobStore
jobs=JobStore(Path(sys.argv[1]))
if sys.argv[2]=='before_commit':
 connect=jobs._connect
 def interrupted():
  db=connect()
  db.set_trace_callback(lambda sql: os._exit(23) if sql=='COMMIT' else None)
  return db
 jobs._connect=interrupted
jobs.update('job',status='completed',collection_recovery=json.loads(sys.argv[3]))
os._exit(24)
'''
    result = subprocess.run([sys.executable, '-c', script, str(jobs.db_path), crash, json.dumps(summary)])
    assert result.returncode == (23 if crash == 'before_commit' else 24)
    job = jobs.get('job')
    assert job['status'] == ('running' if crash == 'before_commit' else 'completed')
    assert job['control']['stop_all_requested'] is True and job['control']['crawl_epoch'] == 9
    if crash == 'before_commit':
        assert 'collection_recovery' not in job['control']
    else:
        assert job['control']['collection_recovery'] == summary


def test_invalid_summary_cannot_commit_completed_status(tmp_path):
    jobs = JobStore(tmp_path/'invalid.sqlite3')
    jobs.create(job_id='job')
    jobs.update('job', status='running')
    with pytest.raises(ValueError):
        jobs.update('job', status='completed', collection_recovery={'version': 999})
    assert jobs.get('job')['status'] == 'running'


def test_real_pipeline_death_after_completed_keeps_atomic_summary(recovery_setup, tmp_path, monkeypatch):
    import os
    import traceback
    from tests.test_ordinary_recovery_pipeline import test_full_run_marked_admission_uses_recovery_factory_without_preleasing
    original = JobStore.update
    def crash_after_completion(jobs, job_id, **fields):
        original(jobs, job_id, **fields)
        if fields.get('status') == 'completed':
            os._exit(73)
    monkeypatch.setattr(JobStore, 'update', crash_after_completion)
    pid = os.fork()
    if pid == 0:
        try:
            test_full_run_marked_admission_uses_recovery_factory_without_preleasing(
                recovery_setup, tmp_path, monkeypatch, 'select', verification=False)
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        os._exit(2)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73
    job = JobStore(tmp_path/'jobs.sqlite3').get('job-rot')
    assert job['status'] == 'completed'
    assert job['control']['collection_recovery']['version'] == 1


@pytest.mark.parametrize('protocol', [1, 2])
@pytest.mark.parametrize('published', [False, True])
def test_real_report_generating_takeover_reconciles_receipt_without_provider_replay(
        confirmed, creation_stack, pool_setup, tmp_path, monkeypatch, protocol, published):
    from datetime import timedelta
    from backend.audit_agent.config import settings
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.service import InvestigationCreationService
    from backend.investigation_creation.contracts import CreateDraftCommand, ConfirmAndQueueCommand
    from backend.investigation_creation.principal import Principal
    from backend.task_admission.store import AdmissionStore
    from tests.test_investigation_creation_m3 import (
        FakeConfigurationResolver, PassThroughDraftResourceService,
        FakeExecutionAdapter, FakeReportAdapter, FakeSessionAdapter, configuration_payload,
    )
    s = pool_setup
    monkeypatch.setattr(settings, 'triage_mode', 'select')
    if protocol == 1:
        store = InvestigationCreationStore(tmp_path/'ordinary-report.sqlite3', account_db=s.accounts.db_path)
        service = InvestigationCreationService(store, configuration_resolver=FakeConfigurationResolver(),
            resource_service=PassThroughDraftResourceService())
        configuration = configuration_payload()
        configuration['platform'] = 'dy'
        configuration['collection']['crawler_account_id'] = s.ids[0]
        configuration['analysis']['analyze_limit'] = 1
        principal = Principal(s.owners[0])
        draft = service.create_draft(CreateDraftCommand(title='report takeover', objective='offline',
            configuration=configuration), principal=principal)
        initial = service.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id,
            expected_revision=1, confirmed=True, idempotency_key='report-takeover'), principal=principal)
    else:
        adapter, configuration = confirmed
        store = creation_stack['creation_store']
        initial = store.get_run_for_job(adapter.job_id_for_run(configuration['_verified_geographic_binding']['run_id']))
        if initial is None:
            initial = store.get_run_for_worker(configuration['_verified_geographic_binding']['run_id'])
        user = s.auth.create_user(username='report-owner', password='offline report fixture password', activation_mode='created_at')
        with s.auth._connect() as db:
            db.execute('UPDATE app_users SET id=? WHERE id=?', (initial.owner_principal, user['id']))
        s.auth.unregister_crawler_account(s.ids[0])
        s.auth.register_crawler_account(s.ids[0], initial.owner_principal)
        store.admission = AdmissionStore(store.db_path, auth_db=s.auth.db_path,
            account_db=s.accounts.db_path, enabled=True)
        payload = dict(initial.confirmed_configuration['execution'], collection_recovery_protocol=2,
                       crawler_account_id=s.ids[0])
        with store.admission.connect() as db:
            store.admission.reserve(db, owner=initial.owner_principal, task_id=initial.id,
                kind='investigation', key='report-takeover', payload=payload)
    admission = store.admission.for_task(initial.id)
    assert json.loads(admission['payload_json'])['collection_recovery_protocol'] == protocol
    old = store.claim_next('original-report-worker')
    store.admission.start(old.id, old.claim_token)
    job_id = (configuration['_verified_geographic_binding']['job_id'] if protocol == 2
              else FakeExecutionAdapter.job_id_for_run(initial.id))
    old = store.bind_job(old.id, old.claim_token, job_id)
    old = store.mark_pipeline_started(old.id, old.claim_token)
    old = store.mark_pipeline_returned(old.id, old.claim_token)
    old = store.mark_report_generating(old.id, old.claim_token)
    binding = store.get_report_binding(old.id)
    store.bind_report_generation_started(old.id, generation_key=binding.generation_key,
        r31_run_id='original-generation', report_version_id='original-publication')
    execution = FakeExecutionAdapter()
    state = execution.completed_state()
    state['audit_results'] = [{'content_key': 'one', 'decision': 'pass', 'risk_level': 'none'}]
    if protocol == 2:
        state['control'] = {'geographic_selection': dict(unfinished_queries=[], reasons=[],
            reserved=0, collected=1, handed_off=1, collected_not_delivered=0)}
    execution.jobs[job_id] = state
    report, sessions = FakeReportAdapter(), FakeSessionAdapter()
    if published:
        report.published_by_task[job_id] = ('original-generation', 'original-publication')
    def forbidden_provider(*args, **kwargs):
        pytest.fail('unknown or already published provider operation was replayed')
    report.generate = forbidden_provider
    s.auth.unregister_crawler_account(s.ids[0])
    now = store.clock()
    store.clock = lambda: now + timedelta(seconds=600)
    worker = InvestigationWorker(store, execution_adapter=execution, report_adapter=report,
        session_adapter=sessions, worker_id='replacement-report-worker')
    result = worker._run_once()
    assert result.id == initial.id and result.job_id == job_id
    assert result.claim_token != old.claim_token
    assert execution.pipeline_calls == 0 and report.generate_calls == 0 and report.find_calls == 1
    binding_after = store.get_report_binding(initial.id)
    assert binding_after.r31_run_id == 'original-generation'
    if published:
        assert result.status == RunStatus.PUBLISHED and result.report_version_id == 'original-publication'
        assert report.verify_calls == 1 and sessions.calls == 1
        assert binding_after.state == 'PUBLISHED'
    else:
        assert result.status == RunStatus.INTERRUPTED and result.error_code == 'report_generation_result_unknown'
        assert report.verify_calls == sessions.calls == 0 and binding_after.state == 'STARTED'


@pytest.mark.parametrize('source', ['valid', 'missing', 'mismatch'])
def test_verified_adapter_reads_persisted_geo_without_constructing_runner(
        make_geo, confirmed, creation_stack, source):
    from backend.task_admission.store import AdmissionStore
    from backend.task_admission.execution import execution_context
    from backend.investigation_creation.worker import _LeaseHeartbeat
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    s, make = make_geo
    geo, _ = make(Producer(search_failures=2))
    geo.run()
    bound_pipeline(s, geo)
    adapter, cfg = confirmed
    store = creation_stack['creation_store']
    store.admission = AdmissionStore(store.db_path, auth_db=s.auth.db_path,
        account_db=s.accounts.db_path, enabled=True)
    initial = store.get_run_for_worker(cfg['_verified_geographic_binding']['run_id'])
    job_id = adapter.job_id_for_run(initial.id)
    payload = dict(initial.confirmed_configuration['execution'], collection_recovery_protocol=2, crawler_account_id=s.ids[0])
    with store.admission.connect() as db:
        store.admission.reserve(db, owner=initial.owner_principal, task_id=initial.id,
            kind='investigation', key='summary', payload=payload, job_id=job_id)
    run = store.claim_next('summary-reader')
    run = store.bind_job(run.id, run.claim_token, job_id)
    with store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET queue_state='RUNNING',execution_token=?", (run.claim_token,))
    state = s.recovery.snapshot()
    contract = state['works']['geographic-contract']['descriptor']['contract']
    contract.update(config_hash=cfg['_verified_geographic_binding']['config_hash'],
                    p2_digest=cfg['_verified_geographic_binding']['p2_digest'])
    if source == 'mismatch':
        contract['config_hash'] = 'wrong'
    CollectionRecoveryStore.install(store.db_path)
    if source != 'missing':
        with store._connect() as db:
            db.execute('INSERT INTO collection_recovery_runs VALUES(?,1,?)', (run.id, json.dumps(state)))
    adapter.creation_store = store
    with execution_context(store.admission, run.id, run.claim_token), _LeaseHeartbeat(
            store, run.id, run.claim_token, interval_seconds=.05):
        if source == 'valid':
            adapter.refresh_collection_recovery_summary(run)
            summary = adapter.job_store.get(job_id)['control']['collection_recovery']
            assert summary['auth_failures'] == 2
            assert summary['continuity']['degraded_sessions'] == 1
        else:
            with pytest.raises(RecoveryDeferred) as deferred:
                adapter.refresh_collection_recovery_summary(run)
            assert deferred.value.reason == 'recovery_summary_reconciliation_required'
            assert 'collection_recovery' not in adapter.job_store.get(job_id)['control']


from test_collection_recovery_control_api import control_stack


def test_completed_takeover_defers_before_new_report_when_summary_source_missing(control_stack):
    from backend.investigation_creation.execution_health import current_health
    s = control_stack
    s.jobs.update(s.job, status='completed', crawl_status='completed', analysis_status='completed')
    s.stats.update(queued_analysis_count=0, analyzing_count=0, completed_analysis_count=1)
    with s.store._connect() as db:
        db.execute("UPDATE investigation_runs SET status='RUNNING',recovery_required=1,claim_token='',heartbeat_at='' WHERE id=?", (s.initial.id,))
    with s.store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET queue_state='RUNNING' WHERE task_id=?", (s.initial.id,))
    calls = []
    def missing(run):
        health = current_health()
        assert health.run_id == run.id and health.claim_token == run.claim_token
        health.checkpoint()
        calls.append(run.id)
        raise RecoveryDeferred('recovery_summary_reconciliation_required')
    s.execution.refresh_collection_recovery_summary = missing
    result = s.worker.run_once()
    assert result.status == RunStatus.INTERRUPTED
    assert result.error_code == 'collection_recovery_recovery_summary_reconciliation_required'
    assert calls == [s.initial.id] and s.calls == []
    assert s.store.get_report_binding(s.initial.id) is None
    assert s.worker.report_adapter.generate_calls == 0
    assert s.jobs.get(s.job)['status'] == 'completed'


@pytest.mark.parametrize('committed', [False, True])
def test_summary_projection_database_failure_defers_and_rechecks_before_retry(tmp_path, monkeypatch, committed):
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    jobs = JobStore(tmp_path/'projection.sqlite3')
    jobs.create(job_id='j', platform='dy')
    jobs.update_control('j', crawl_stop_requested=True)
    original_control = jobs.get('j')['control']
    adapter = AuditPipelineExecutionAdapter.__new__(AuditPipelineExecutionAdapter)
    adapter.job_store = jobs
    reads = []
    summary = summarize_recovery(ledger())
    adapter.collection_recovery_summary = lambda run: reads.append(run.id) or summary
    original = jobs.update
    def uncertain(*args, **kwargs):
        if committed:
            original(*args, **kwargs)
        raise sqlite3.OperationalError('unconfirmed summary write')
    monkeypatch.setattr(jobs, 'update', uncertain)
    run = SimpleNamespace(id='run', job_id='j')
    with pytest.raises(RecoveryDeferred) as deferred:
        adapter.refresh_collection_recovery_summary(run)
    assert deferred.value.reason == 'recovery_summary_publication_unknown'
    assert ('collection_recovery' in jobs.get('j')['control']) == committed
    monkeypatch.setattr(jobs, 'update', original)
    adapter.refresh_collection_recovery_summary(run)
    assert reads == ['run', 'run']
    assert jobs.get('j')['control'] == {**original_control, 'collection_recovery': summary}


@pytest.mark.parametrize('reason', ['recovery_summary_reconciliation_required',
    'geographic_summary_reconciliation_required', 'recovery_summary_publication_unknown'])
def test_summary_defer_preserves_completed_crawl_through_scheduler_reconciliation(control_stack, reason):
    s = control_stack
    s.api('resume_analysis')
    def deferred(job_id, configuration):
        assert configuration['_resume_action'] == 'resume_analysis'
        s.jobs.update(job_id, status='analysis_running', crawl_status='completed', analysis_status='running')
        raise RecoveryDeferred(reason)
    s.execution.run_pipeline = deferred
    result = s.worker.run_once()
    assert result.status == RunStatus.INTERRUPTED
    assert result.error_code == 'collection_recovery_' + reason
    job = s.jobs.get(s.job)
    assert job['status'] == 'interrupted' and job['crawl_status'] == 'completed'
    assert job['analysis_status'] == 'running'
    assert s.store.admission.for_task(s.initial.id)['queue_state'] == 'HELD'
    assert s.worker.report_adapter.generate_calls == 0
    with s.store._connect() as db:
        assert db.execute('SELECT state FROM investigation_resume_commands').fetchone()[0] == 'finished'
