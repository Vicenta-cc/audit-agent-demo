"""Auth-required control -> durable admission -> real Scheduler/Worker dispatch.

Private databases only. Existing frozen-config fixtures, pipeline and report
providers are offline substitutes; no HTTP server or platform is contacted.
"""
import json
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from backend.investigation_creation.principal import Principal
from backend.investigation_creation.contracts import RunStatus
from test_geographic_runtime_pipeline import confirmed
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_on_demand_accounts import pool_setup


@pytest.fixture(params=[1, 2], ids=['ordinary', 'geographic'])
def control_stack(request, confirmed, creation_stack, pool_setup, tmp_path, monkeypatch):
    from backend import main
    from backend.application_auth.service import ApplicationAuthService
    from backend.audit_agent.job_store import JobStore
    from backend.audit_agent.ingestion import IngestionStore
    from backend.investigation_creation.execution_health import current_health
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.service import InvestigationCreationService
    from backend.investigation_creation.contracts import CreateDraftCommand, ConfirmAndQueueCommand
    from backend.investigation_creation.worker import InvestigationWorker
    from backend.task_admission.store import AdmissionStore
    from backend.task_admission import legacy
    from test_investigation_creation_m3 import (
        FakeConfigurationResolver, PassThroughDraftResourceService,
        FakeExecutionAdapter, FakeReportAdapter, FakeSessionAdapter, configuration_payload,
    )
    s = pool_setup
    protocol = request.param
    if protocol == 1:
        store = InvestigationCreationStore(tmp_path/'ordinary-control.sqlite3', account_db=s.accounts.db_path)
        service = InvestigationCreationService(store, configuration_resolver=FakeConfigurationResolver(),
            resource_service=PassThroughDraftResourceService())
        configuration = configuration_payload()
        configuration['platform'] = 'dy'
        configuration['collection']['crawler_account_id'] = s.ids[0]
        configuration['analysis']['analyze_limit'] = 3
        owner = Principal(s.owners[0])
        draft = service.create_draft(CreateDraftCommand(title='control', objective='offline',
            configuration=configuration), principal=owner)
        initial = service.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id,
            expected_revision=1, confirmed=True, idempotency_key='original-confirmation'), principal=owner)
        jobs = JobStore(tmp_path/'ordinary-jobs.sqlite3')
        job = FakeExecutionAdapter.job_id_for_run(initial.id)
        jobs.create(job_id=job, owner_user_id=owner.id, platform='dy', run_crawler=True,
                    analyze_limit=3, crawler_account_id=s.ids[0])
    else:
        adapter, configuration = confirmed
        store = creation_stack['creation_store']
        initial = store.get_run_for_worker(configuration['_verified_geographic_binding']['run_id'])
        owner = Principal(initial.owner_principal)
        user = s.auth.create_user(username='control-geo', password='offline test password', activation_mode='created_at')
        with s.auth._connect() as db:
            db.execute('UPDATE app_users SET id=? WHERE id=?', (owner.id, user['id']))
        s.auth.unregister_crawler_account(s.ids[0])
        s.auth.register_crawler_account(s.ids[0], owner.id)
        jobs, job = adapter.job_store, configuration['_verified_geographic_binding']['job_id']
        store.admission = AdmissionStore(store.db_path, auth_db=s.auth.db_path,
            account_db=s.accounts.db_path, enabled=True)
        payload = dict(initial.confirmed_configuration['execution'], collection_recovery_protocol=2,
                       crawler_account_id=s.ids[0])
        with store.admission.connect() as db:
            store.admission.reserve(db, owner=owner.id, task_id=initial.id, kind='investigation',
                key='original-confirmation', payload=payload)
    admission = store.admission.for_task(initial.id)
    assert json.loads(admission['payload_json'])['collection_recovery_protocol'] == protocol
    old = store.claim_next('original-worker')
    store.admission.start(old.id, old.claim_token)
    store.bind_job(old.id, old.claim_token, job)
    store.mark_pipeline_started(old.id, old.claim_token)
    store.mark_interrupted(old.id, old.claim_token, error_code='audit_job_stopped', error_message='paused')
    with store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET queue_state='HELD' WHERE task_id=?", (old.id,))
    jobs.update(job, status='analysis_paused', crawl_status='stopped', analysis_status='paused')
    jobs.update_control(job, analysis_paused=True, crawl_epoch=7)
    ingestion = IngestionStore(tmp_path/'control-ingestion.sqlite3')
    with ingestion._connect() as db:
        for index, status in enumerate(('completed', 'queued'), 1):
            db.execute("INSERT INTO contents (id,platform,content_key,analyze_status,first_seen_at,last_seen_at) "
                       "VALUES (?,'dy',?,?,?,?)", (index, 'offline-'+str(index), status, store._now_text(), store._now_text()))
            db.execute("INSERT INTO task_contents (task_id,content_id,analyze_status,created_at,updated_at) "
                       "VALUES (?,?,?,?,?)", (job, index, status, store._now_text(), store._now_text()))
    stats = ingestion.stats_for_task(job)
    execution = FakeExecutionAdapter()
    execution.job_store = jobs
    execution.crawler_account_store = s.accounts
    execution.job_id_for_run = lambda run_id: job
    execution.get_job_state = lambda job_id: {**jobs.get(job_id), 'task_stats': dict(stats)}
    calls = []
    def pipeline(job_id, cfg):
        current = store.get_run_for_worker(initial.id)
        row = store.admission.for_task(initial.id)
        assert current.claim_token and current.claim_token != old.claim_token
        assert row['execution_token'] == current.claim_token
        assert store.owns_claim(current.id, current.claim_token)
        health = current_health()
        assert health.claim_token == current.claim_token and health._thread.is_alive()
        health.checkpoint()
        with store._connect() as db:
            command = dict(db.execute('SELECT * FROM investigation_resume_commands').fetchone())
        assert command['state'] == 'started' and command['request_key'] == 'control-request'
        api(cfg['_resume_action'])
        assert store.get_run_for_worker(initial.id).claim_token == current.claim_token
        assert store.admission.for_task(initial.id)['execution_token'] == current.claim_token
        with store._connect() as db:
            assert db.execute('SELECT state FROM investigation_resume_commands').fetchone()[0] == 'started'
        calls.append((job_id, dict(cfg), current.claim_token))
        # This provider substitute deliberately leaves an interrupted analysis;
        # report generation and actual content analysis have separate tests.
        jobs.update(job_id, status='analysis_paused', crawl_status='stopped', analysis_status='paused')
    execution.run_pipeline = pipeline
    worker = InvestigationWorker(store, execution_adapter=execution,
        report_adapter=FakeReportAdapter(), session_adapter=FakeSessionAdapter(),
        worker_id='control-worker', heartbeat_interval_seconds=.05)
    monkeypatch.setattr(main, 'job_store', jobs)
    monkeypatch.setattr(main, 'ingestion_store', ingestion)
    monkeypatch.setattr(main, 'investigation_creation_store', store)
    monkeypatch.setattr(main, 'auth_service', ApplicationAuthService(s.auth))
    monkeypatch.setattr(main, 'enrich_job', lambda value: value)
    def forbidden(*args, **kwargs):
        pytest.fail('marked investigation must not use legacy resume/dispatch')
    monkeypatch.setattr(legacy, 'enqueue_resume', forbidden)
    dispatch_one = legacy.dispatch_one
    def legacy_probe(worker, task_id):
        before = store.get_run_for_worker(task_id)
        assert dispatch_one(worker, task_id) is None
        assert store.get_run_for_worker(task_id) == before
        return None
    monkeypatch.setattr(legacy, 'dispatch_one', legacy_probe)
    def api(action, key='control-request', principal=None):
        background = BackgroundTasks()
        result = main.control_job(job, main.JobControlRequest(action=action), background,
            principal=principal or owner, idempotency_key=key)
        assert background.tasks == []
        return result
    return SimpleNamespace(store=store, jobs=jobs, worker=worker, execution=execution, api=api,
        initial=initial, old=old, job=job, owner=owner, auth=s.auth, accounts=s,
        admission=admission, calls=calls, stats=stats, protocol=protocol)


@pytest.mark.parametrize('action', ['resume_analysis', 'finish_collection'])
def test_authenticated_control_retains_run_and_admission_through_real_dispatch(control_stack, action):
    s = control_stack
    s.auth.unregister_crawler_account(s.accounts.ids[0])
    assert s.api(action)['recovery_status'] == 'queued'
    queued = s.store.get_run_for_worker(s.initial.id)
    assert queued.idempotency_key == s.initial.idempotency_key
    assert queued.confirmed_configuration == s.initial.confirmed_configuration
    assert queued.pipeline_started_at
    row = s.store.admission.for_task(queued.id)
    assert row['id'] == s.admission['id'] and row['queue_state'] == 'QUEUED'
    assert 'resume_action' not in json.loads(row['payload_json'])
    s.api(action)
    assert s.store.get_run_for_worker(queued.id) == queued
    result = s.worker.run_once()
    assert result.id == queued.id and result.job_id == s.job
    assert len(s.calls) == 1 and s.calls[0][1]['_resume_action'] == action
    assert result.status == RunStatus.INTERRUPTED
    assert s.jobs.get(s.job)['control']['crawl_epoch'] == 7
    with s.store._connect() as db:
        commands = [dict(row) for row in db.execute('SELECT * FROM investigation_resume_commands')]
        assert db.execute('SELECT COUNT(*) FROM investigation_runs').fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM task_admissions').fetchone()[0] == 1
    assert len(commands) == 1 and commands[0]['state'] == 'finished'
    assert commands[0]['request_key'] == 'control-request'
    if action == 'finish_collection':
        assert s.jobs.get(s.job)['control']['collection_finalized'] is True
        with pytest.raises(HTTPException) as error:
            s.api('resume_crawl', key='must-not-recollect')
        assert error.value.status_code == 409
        assert len(s.calls) == 1


@pytest.mark.parametrize('change', ['other_owner', 'cancelled', 'disabled'])
def test_control_authority_is_rechecked_without_creating_resume(control_stack, change):
    from backend.task_admission.store import AdmissionError
    s = control_stack
    principal = s.owner
    if change == 'other_owner':
        principal = Principal(s.accounts.owners[1])
    elif change == 'cancelled':
        s.store.admission.cancel(s.initial.id, s.owner.id)
    else:
        s.auth.update_user(s.owner.id, actor_user_id='fixture', status='disabled')
    with pytest.raises((HTTPException, AdmissionError)):
        s.api('resume_analysis', principal=principal)
    with s.store._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_resume_commands').fetchone()[0] == 0
    assert not s.calls


def test_cancel_after_enqueue_wins_over_worker_dispatch(control_stack):
    s = control_stack
    s.api('resume_analysis')
    s.api('stop_all', key='cancel')
    assert s.worker.run_once() is None
    assert not s.calls
    assert s.store.admission.for_task(s.initial.id)['decision'] == 'CANCELLED'


def test_real_wait_exhaustion_projects_finishable_job_before_control(control_stack, tmp_path):
    from backend.audit_agent.collection_recovery import BudgetPlan
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
    from backend.audit_agent.job_state import available_job_actions
    from backend.investigation_creation.execution_health import current_health
    s = control_stack
    CollectionRecoveryStore.install(s.store.db_path)
    s.api('resume_analysis')
    observed = []
    def exhaust(job_id, cfg):
        health = current_health()
        assert health is not None
        health.checkpoint()
        recovery = CollectionRecoveryStore(s.store.db_path, s.initial.id, health.claim_token,
                                           local_health_check=health.check)
        recovery.freeze('freeze-control', BudgetPlan(1, tuple(s.accounts.ids), 1))
        recovery.wait('already-waiting', event='begin', now_ms=1000, reason='shared_recovery_probe_required')
        runner = CollectionRecoveryRunner(None, recovery, health, tmp_path/'wait-output',
            None, health.checkpoint, clock_ms=lambda: 3_601_000)
        s.jobs.update(job_id, status='running', crawl_status='running', analysis_status='running')
        observed.append(recovery)
        error = RecoveryDeferred('shared_recovery_probe_required')
        error.recovery_runner = runner
        raise error
    s.execution.run_pipeline = exhaust
    result = s.worker.run_once()
    assert result.status == RunStatus.INTERRUPTED
    assert result.error_code == 'collection_recovery_wait_budget_exhausted'
    assert len(observed) == 1
    state = observed[0].snapshot()
    assert state['wait_used_ms'] == 3_600_000
    job = s.jobs.get(s.job)
    assert available_job_actions(job, s.stats)['finish_collection'], job
    assert s.api('finish_collection', key='finish-after-exhaustion')['recovery_status'] == 'queued'
    assert s.store.admission.for_task(s.initial.id)['id'] == s.admission['id']
    assert observed[0].snapshot()['wait_used_ms'] == 3_600_000


def test_duplicate_key_cannot_change_authorized_action(control_stack):
    s = control_stack
    s.api('resume_analysis')
    before = s.store.get_run_for_worker(s.initial.id)
    with pytest.raises(HTTPException) as error:
        s.api('finish_collection')
    assert error.value.status_code == 409
    assert s.store.get_run_for_worker(s.initial.id) == before
    with s.store._connect() as db:
        rows = db.execute('SELECT request_key,action FROM investigation_resume_commands').fetchall()
    assert [tuple(row) for row in rows] == [('control-request', 'resume_analysis')]


@pytest.mark.parametrize('action', ['resume_analysis', 'finish_collection'])
def test_metadata_resume_does_not_reopen_or_block_on_paused_collection(control_stack, action):
    s = control_stack
    s.jobs.update(s.job, status='crawl_paused', crawl_status='stopped', analysis_status='paused')
    s.jobs.update_control(s.job, crawl_stop_requested=True)
    s.api(action)
    result = s.worker.run_once()
    assert result.id == s.initial.id
    assert len(s.calls) == 1 and s.calls[0][1]['_resume_action'] == action
    control = s.jobs.get(s.job)['control']
    assert control['crawl_stop_requested'] is True and control['crawl_epoch'] == 7
    if action == 'finish_collection':
        assert control['collection_finalized'] is True


def test_finish_after_platform_verification_publishes_existing_results(control_stack, monkeypatch):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    from backend.audit_agent.job_state import available_job_actions

    s = control_stack
    def verification_required(job_id, cfg):
        s.jobs.update(job_id, status='running', crawl_status='running')
        raise RecoveryDeferred('platform_verification_required')

    s.execution.run_pipeline = verification_required
    s.api('resume_crawl', key='before-verification')
    interrupted = s.worker.run_once()
    assert interrupted.error_code == 'collection_recovery_platform_verification_required'
    assert available_job_actions(s.jobs.get(s.job), s.stats)['finish_collection']
    with pytest.raises(HTTPException) as blocked:
        s.api('resume_crawl', key='after-verification')
    assert blocked.value.status_code == 409

    s.api('finish_collection')
    s.api('finish_collection')
    def finish_analysis(job_id, cfg):
        assert cfg['_resume_action'] == 'finish_collection'
        assert s.jobs.get(job_id)['control']['collection_finalized']
        s.jobs.update(job_id, status='completed', analysis_status='completed', crawl_status='stopped')
        if s.protocol == 2:
            s.jobs.update_control(job_id, geographic_selection=dict(
                unfinished_queries=['uncollected'], reasons=['paused'], reserved=0,
                collected=2, handed_off=2, collected_not_delivered=0))
        s.stats.update(completed_analysis_count=2, pending_analysis_count=0, queued_analysis_count=0)

    get_job_state = s.execution.get_job_state
    s.execution.get_job_state = lambda job_id: dict(get_job_state(job_id), audit_results=[
        dict(content_key=key, decision='pass', risk_level='none') for key in ('offline-1', 'offline-2')])
    s.execution.run_pipeline = finish_analysis
    monkeypatch.setattr(s.execution, 'refresh_collection_recovery_summary', lambda run: None, raising=False)
    published = s.worker.run_once()
    assert published.status == RunStatus.PUBLISHED, published.error_code
    assert published.report_version_id and s.worker.report_adapter.generate_calls == 1
    assert s.jobs.get(s.job)['crawl_status'] == 'stopped'


def test_deferred_finish_never_switches_to_crawling(control_stack):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred

    s = control_stack

    def deferred_summary(job_id, cfg):
        assert cfg['_resume_action'] == 'finish_collection'
        error = RecoveryDeferred('recovery_summary_reconciliation_required')
        error.recovery_runner = SimpleNamespace(wait_for_resume=lambda reason: pytest.fail(reason))
        raise error

    s.execution.run_pipeline = deferred_summary
    s.api('finish_collection')
    result = s.worker.run_once()
    assert result.error_code == 'collection_recovery_recovery_summary_reconciliation_required'
    assert s.jobs.get(s.job)['control']['collection_finalized']
    assert s.worker.report_adapter.generate_calls == 0
