"""Worker recovery boundaries with private SQLite and offline pipeline substitutes."""
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.investigation_creation.errors import LeaseLostError
from backend.investigation_creation.store import InvestigationCreationStore
from backend.investigation_creation.worker import InvestigationWorker, _LeaseHeartbeat
from tests.test_execution_heartbeat_continuity import store
from tests.test_on_demand_accounts import pool_setup
from tests.test_geographic_runtime_pipeline import confirmed
from tests.test_investigation_creation_conversation import creation_stack
from tests.test_ruleset_proposal_presentation import content


def worker_for(store, pipeline, protocol=1, state=None):
    payload = dict(platform='dy', crawl_mode='search', collection_recovery_protocol=protocol)
    if protocol == 2:
        payload['geographic_plan'] = {'plan_digest': 'private'}
    store.admission = SimpleNamespace(enabled=True, for_task=lambda task:
        dict(kind='investigation', payload_json=json.dumps(payload)))
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker.store = store
    worker.execution_adapter = SimpleNamespace(run_pipeline=pipeline,
        get_job_state=lambda job: state if state is not None else {'status': 'running', 'control': {}})
    return worker


@pytest.mark.parametrize('protocol', [1, 2])
def test_defer_reenters_same_job_with_same_live_heartbeat(store, protocol):
    calls, waits = [], []
    run = SimpleNamespace(id='run', claim_token='claim')
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05) as lease:
        thread = lease._thread
        def wait(reason):
            lease.assert_owned()
            assert lease._thread is thread and thread.is_alive()
            waits.append(reason)
        runner = SimpleNamespace(wait_for_resume=wait)
        def pipeline(job, configuration):
            calls.append((job, dict(configuration)))
            if len(calls) == 1:
                error = RecoveryDeferred('reconcile_original_attempt')
                error.recovery_runner = runner
                raise error
        worker = worker_for(store, pipeline, protocol)
        worker._run_pipeline_with_recovery(run, 'job', {'keyword': 'kept'}, lease)
    assert waits == ['reconcile_original_attempt']
    assert calls == [('job', {'keyword': 'kept'}),
                     ('job', {'keyword': 'kept', '_resume_action': 'resume_crawl'})]


def test_wait_budget_exhaustion_is_terminal_without_restarting_timer(store):
    calls = []
    def wait(reason):
        calls.append('wait')
        raise RecoveryDeferred('wait_budget_exhausted')
    def pipeline(*args):
        calls.append('pipeline')
        error = RecoveryDeferred('unknown')
        error.recovery_runner = SimpleNamespace(wait_for_resume=wait)
        raise error
    worker = worker_for(store, pipeline)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05) as lease:
        with pytest.raises(RecoveryDeferred) as error:
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', {}, lease)
    assert error.value.reason == 'wait_budget_exhausted'
    assert calls == ['pipeline', 'wait']


@pytest.mark.parametrize('control', ['stop_all_requested', 'crawl_stop_requested'])
def test_user_stop_preserves_control_and_prevents_pipeline(store, control):
    state = {'status': 'running', 'control': {control: True, 'crawl_epoch': 7}}
    calls = []
    worker = worker_for(store, lambda *a: calls.append(a), state=state)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05) as lease:
        with pytest.raises(RecoveryDeferred) as error:
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', {}, lease)
    assert error.value.reason == 'user_stopped'
    assert calls == [] and state['control'] == {control: True, 'crawl_epoch': 7}


def test_independent_process_claim_replacement_prevents_reentry(store):
    calls = []
    def wait(reason):
        subprocess.run([sys.executable, '-c',
            "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute(\"UPDATE investigation_runs SET claim_token='replacement'\"); db.commit(); db.close()",
            str(store.db_path)], check=True)
    def pipeline(*args):
        calls.append(True)
        error = RecoveryDeferred('pending')
        error.recovery_runner = SimpleNamespace(wait_for_resume=wait)
        raise error
    worker = worker_for(store, pipeline)
    with pytest.raises(LeaseLostError):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', {}, lease)
    assert len(calls) == 1


@pytest.mark.parametrize('protocol', [None, True, 3])
def test_unmarked_tasks_never_enter_automatic_wait(store, protocol):
    waits = []
    def pipeline(*args):
        error = RecoveryDeferred('pending')
        error.recovery_runner = SimpleNamespace(wait_for_resume=lambda reason: waits.append(reason))
        raise error
    worker = worker_for(store, pipeline, protocol)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05) as lease:
        with pytest.raises(RecoveryDeferred):
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', {}, lease)
    assert waits == []


def test_started_resume_uses_original_request_and_never_repeats_prepare(store):
    with sqlite3.connect(store.db_path) as db:
        db.execute('CREATE TABLE investigation_resume_commands(request_key TEXT,run_id TEXT,state TEXT,action TEXT)')
        db.execute("INSERT INTO investigation_resume_commands VALUES('original','run','started','resume_crawl')")
    prepared = []
    assert store.take_local_resume('run', 'claim') is None
    result = store.take_local_resume('run', 'claim', include_started=True, start=True,
        request_key='original', prepare=lambda: prepared.append(True))
    assert result['request_key'] == 'original' and result['state'] == 'started' and prepared == []
    with pytest.raises(LeaseLostError):
        store.take_local_resume('run', 'claim', include_started=True, start=True, request_key='invented')
    store.finish_local_resume('run', 'claim', 'original')
    assert store.take_local_resume('run', 'claim', include_started=True) is None


@pytest.mark.parametrize('protocol', [1, 2])
def test_takeover_rechecks_user_but_allows_revoked_original_account(pool_setup, protocol):
    s = pool_setup
    payload = dict(platform='dy', crawl_mode='search', collection_recovery_protocol=protocol)
    if protocol == 2:
        payload['geographic_plan'] = {'plan_digest': 'private'}
    with s.admission.connect() as db:
        db.execute('CREATE TABLE investigation_resume_commands (run_id TEXT,state TEXT)')
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(payload),))
    checked = []
    original = s.admission.validate_user
    def validate(db, owner, account_id=''):
        checked.append(account_id)
        return original(db, owner, account_id)
    s.admission.validate_user = validate
    s.auth.unregister_crawler_account(s.ids[0])
    s.admission.start('run', 'claim')
    assert checked == ['']
    with pytest.raises(Exception) as error:
        s.admission.start('run', 'wrong-claim')
    assert getattr(error.value, 'code', '') == 'EXECUTION_FENCED'
    with s.admission.connect() as db:
        db.execute("UPDATE task_admissions SET queue_state='QUEUED'")
    with pytest.raises(Exception) as error:
        s.admission.start('run', 'claim')
    assert getattr(error.value, 'code', '') == 'CRAWLER_ACCOUNT_FORBIDDEN'
    assert checked[-1] == s.ids[0]

@pytest.mark.parametrize('protocol', [1, 2, None])
def test_takeover_dispatches_only_marked_live_jobs_to_same_run(store, protocol):
    worker = worker_for(store, lambda *a: None, protocol)
    run = SimpleNamespace(id='run', claim_token='claim', job_id='job', pipeline_started_at='started')
    store.take_local_resume = lambda *a, **kw: None
    worker._validated_configuration_or_fail = lambda current: {'keyword': 'original'}
    worker.execution_adapter.job_id_for_run = lambda ident: 'job'
    calls = []
    worker._continue_collection = lambda current, config: calls.append((current.id, current.job_id, config)) or 'continued'
    worker._classify_job_result = lambda *a, **kw: 'classified'
    result = worker._recover_execution(run)
    assert result == ('continued' if protocol else 'classified')
    assert calls == ([('run', 'job', {'keyword': 'original'})] if protocol else [])


@pytest.mark.parametrize('status', ['completed', 'failed'])
def test_started_command_final_job_is_reconciled_without_pipeline_replay(store, status):
    calls = []
    worker = worker_for(store, lambda *a: calls.append(a), state={'status': status})
    run = SimpleNamespace(id='run', claim_token='claim', job_id='job')
    finished = []
    store.finish_local_resume = lambda *args: finished.append(args)
    worker._classify_job_result = lambda *a, **kw: 'classified'
    result = worker._execute_local_resume(run,
        {'state': 'started', 'action': 'resume_crawl', 'request_key': 'original'})
    assert result == 'classified' and calls == []
    assert finished == [('run', 'claim', 'original')]


def test_adapter_preserves_typed_defer_and_its_runner():
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    runner = object()
    class Pipeline:
        _collection_recovery_runner = runner
        def run(self, request):
            raise RecoveryDeferred('reconcile_original_attempt')
    adapter = AuditPipelineExecutionAdapter.__new__(AuditPipelineExecutionAdapter)
    adapter.pipeline_factory = lambda **kwargs: Pipeline()
    with pytest.raises(RecoveryDeferred) as error:
        adapter.run_pipeline('job', {})
    assert error.value.recovery_runner is runner
    assert error.value.reason == 'reconcile_original_attempt'


def test_hard_failure_never_restarts_automatically(store):
    calls = []
    worker = worker_for(store, lambda *a: calls.append(a),
        state={'status': 'failed', 'control': {'failure': {'code': 'crawler_account_verification_required'}}})
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05) as lease:
        with pytest.raises(RecoveryDeferred) as error:
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', {}, lease)
    assert error.value.reason == 'existing_failure_requires_review' and calls == []


def test_owned_writer_allows_fenced_job_commit_and_blocks_independent_claim(store, tmp_path):
    from backend.audit_agent.job_store import JobStore
    from backend.investigation_creation.execution_health import owned_run_writer
    from backend.investigation_creation.contracts import RunStatus
    jobs = JobStore(tmp_path / 'jobs.sqlite3')
    jobs.create(job_id='job')
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        with owned_run_writer(store, 'run', 'claim', RunStatus.RUNNING):
            jobs.update_control('job', preserved='progress')
            result = subprocess.run([sys.executable, '-c',
                "import sqlite3,sys; db=sqlite3.connect(sys.argv[1], timeout=0); "
                "db.execute(\"UPDATE investigation_runs SET claim_token='replacement'\"); db.commit()",
                str(store.db_path)], capture_output=True, text=True)
            assert result.returncode != 0 and 'database is locked' in result.stderr
        assert jobs.get('job')['control']['preserved'] == 'progress'


def test_owned_writer_rejects_wrong_claim_and_wrong_database(store, tmp_path):
    from backend.investigation_creation.execution_health import owned_run_writer
    from backend.investigation_creation.contracts import RunStatus
    other = SimpleNamespace(db_path=tmp_path/'wrong.sqlite3')
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        for target, claim in [(store, 'wrong'), (other, 'claim')]:
            with pytest.raises(LeaseLostError):
                with owned_run_writer(target, 'run', claim, RunStatus.RUNNING):
                    pytest.fail('wrong writer acquired')
        connect = store._connect
        store._connect = lambda: sqlite3.connect(tmp_path/'different.sqlite3')
        try:
            with pytest.raises(LeaseLostError):
                with owned_run_writer(store, 'run', 'claim', RunStatus.RUNNING):
                    pytest.fail('different actual database acquired')
        finally:
            store._connect = connect


def test_independent_process_stop_keeps_user_control_and_blocks_reentry(store, tmp_path):
    from backend.audit_agent.job_store import JobStore
    jobs = JobStore(tmp_path / 'stop-jobs.sqlite3')
    jobs.create(job_id='job')
    jobs.update('job', status='running')
    calls = []
    def wait(reason):
        subprocess.run([sys.executable, '-c',
            "import sqlite3,sys,json; db=sqlite3.connect(sys.argv[1]); "
            "db.execute('UPDATE jobs SET control=? WHERE id=?', "
            "(json.dumps({'stop_all_requested':True,'crawl_epoch':9}), 'job')); db.commit()",
            str(jobs.db_path)], check=True)
    def pipeline(*args):
        calls.append(True)
        error = RecoveryDeferred('pending')
        error.recovery_runner = SimpleNamespace(wait_for_resume=wait)
        raise error
    worker = worker_for(store, pipeline)
    worker.execution_adapter.get_job_state = jobs.get
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        with pytest.raises(RecoveryDeferred) as error:
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', {}, lease)
    assert error.value.reason == 'user_stopped' and len(calls) == 1
    with sqlite3.connect(jobs.db_path) as db:
        assert json.loads(db.execute("SELECT control FROM jobs WHERE id='job'").fetchone()[0]) == {'stop_all_requested': True, 'crawl_epoch': 9}


def test_protocol_configuration_defers_account_availability_but_keeps_provider_checks(pool_setup):
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    from backend.task_admission.execution import execution_context
    s = pool_setup
    payload = dict(platform='dy', crawl_mode='search', collection_recovery_protocol=1)
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(payload),))
    adapter = AuditPipelineExecutionAdapter.__new__(AuditPipelineExecutionAdapter)
    adapter.job_store = SimpleNamespace(get=lambda job: {'control': {}})
    adapter.crawler_account_store = SimpleNamespace(available_accounts=lambda platform:
        pytest.fail('recovery must use authorized on-demand acquisition'))
    providers = []
    adapter._provider_validator = lambda config: providers.append(True)
    configuration = dict(max_notes=1, analyze_limit=1, max_total_notes=1,
        max_concurrency=1, crawler_account_id=s.ids[0], platform='dy')
    with execution_context(s.admission, 'run', 'claim'):
        adapter.validate_m3_configuration(configuration, schema_version='investigation-run-config-v4', job_id='job')
    assert providers == [True]


def test_marked_cancelled_resume_retains_stop_control(store):
    calls = []
    worker = worker_for(store, lambda *args: None)
    worker.execution_adapter.job_store = SimpleNamespace(
        update=lambda *args, **kwargs: calls.append(('update', kwargs)),
        update_control=lambda *args, **kwargs: calls.append(('control', kwargs)))
    store.finish_cancelled_local_resume = lambda *args, project: project('stop_all')
    store.mark_interrupted = lambda *args, **kwargs: 'interrupted'
    assert worker._finish_cancelled_resume(SimpleNamespace(id='run', claim_token='claim', job_id='job')) == 'interrupted'
    assert calls == [('update', dict(status='stopped', crawl_status='stopped', analysis_status='stopped'))]


def test_typed_budget_end_finishes_original_command_without_resetting_ledger(confirmed, creation_stack, monkeypatch):
    from tests.test_local_durable_resume import interrupted
    from backend.audit_agent.collection_recovery import BudgetPlan
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    store, adapter, prior, job = interrupted(confirmed, creation_stack)
    store.enqueue_local_resume(job, action='resume_crawl', request_key='original-budget-command')
    run = store.claim_next('worker')
    CollectionRecoveryStore.install(store.db_path)
    def health_check():
        assert store.owns_claim(run.id, run.claim_token)
    ledger = CollectionRecoveryStore(store.db_path, run.id, run.claim_token, local_health_check=health_check)
    ledger.freeze('freeze', BudgetPlan(1, ('A',), 0))
    ledger.wait('begin', event='begin', now_ms=0, reason='pending')
    ledger.wait('exhaust', event='checkpoint', now_ms=3600000, reason='pending')
    before = ledger.snapshot()
    worker = InvestigationWorker(store, execution_adapter=adapter,
        report_adapter=SimpleNamespace(), session_adapter=SimpleNamespace())
    monkeypatch.setattr(worker, '_collection_recovery_enabled', lambda current: True)
    monkeypatch.setattr(worker, '_refresh_local_routes', lambda *args: None)
    monkeypatch.setattr(adapter, 'validate_m3_configuration', lambda *args, **kwargs: None)
    def deferred(*args):
        raise RecoveryDeferred('wait_budget_exhausted')
    monkeypatch.setattr(worker, '_run_pipeline_with_recovery', deferred)
    result = worker._recover_execution(run)
    assert result.error_code == 'collection_recovery_wait_budget_exhausted'
    with store._connect() as db:
        command = db.execute('SELECT request_key,state FROM investigation_resume_commands').fetchone()
        assert tuple(command) == ('original-budget-command', 'finished')
        # A later permitted local action is represented by its normal admission
        # precondition; finishing this command alone never grants that permission.
        db.execute("UPDATE investigation_runs SET error_code='analysis_pending' WHERE id=?", (run.id,))
    assert store.enqueue_local_resume(job, action='resume_analysis', request_key='later-analysis')
    with store._connect() as db:
        after = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?', (run.id,)).fetchone()[0])
    assert after['launches'] == before['launches'] == 0
    assert after['wait_used_ms'] == before['wait_used_ms'] == 3600000
