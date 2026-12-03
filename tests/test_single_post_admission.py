"""Single-post eligibility with real admission/account and worker lease fences."""
import json
from types import SimpleNamespace

import pytest

from backend.task_admission.execution import collection_recovery_protocol
from backend.task_admission import execution
from backend.task_admission.store import AdmissionError
from backend.investigation_creation.worker import InvestigationWorker, _LeaseHeartbeat
from backend.investigation_creation.errors import LeaseLostError
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from test_collection_spawn_fence import launch_setup, operation, read
from test_on_demand_accounts import pool_setup
from test_execution_heartbeat_continuity import store
from test_single_post_freezing import freeze_stack, detail_draft
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_collection_recovery_control_api import control_stack
from test_geographic_runtime_pipeline import confirmed


def detail(**changes):
    return dict(dict(platform='dy', crawl_mode='detail', collection_recovery_protocol=1,
        post_url='https://www.douyin.com/video/7713537910259250825',
        max_notes=1, max_total_notes=1, analyze_limit=1, keyword='', creator_url='',
        creator_id='', lexicon_keywords=[], lexicon_category='', library_ids=[],
        keyword_source='keyword'), **changes)


def mark(admission, payload, task='run'):
    with admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), task))


INVALID = [dict(collection_recovery_protocol=value) for value in (True, 2, 3, None)] + [
    dict(platform='xhs'), dict(post_url='https://v.douyin.com/example/'),
    dict(post_url='https://www.douyin.com/video/7713537910259250825?extra=1'),
    dict(geographic_plan={}), dict(keyword='query'), dict(creator_url='creator'),
    dict(creator_id='creator'), dict(lexicon_keywords=['query']), dict(lexicon_category='soft'),
    dict(library_ids=['soft']), dict(keyword_source='lexicon'),
] + [{key: value} for key in ('max_notes', 'max_total_notes', 'analyze_limit') for value in (True, 2, '1', None)]


@pytest.mark.parametrize('changes', INVALID)
def test_invalid_detail_contract_cannot_spawn(launch_setup, changes):
    item = launch_setup
    payload = detail(**changes)
    assert collection_recovery_protocol(payload) is None
    mark(item.admission, payload)
    with operation(item), read(item, phase='detail'):
        with pytest.raises(AdmissionError):
            execution.launch_crawler(['offline'])
    assert item.spawned == []


def test_detail_typed_launch_uses_current_authorized_account(launch_setup):
    item = launch_setup
    mark(item.admission, detail())
    item.auth.unregister_crawler_account(item.ids[0])
    with operation(item), read(item, phase='detail'):
        execution.launch_crawler(['offline'])
    assert item.spawned[0]['resource_account_id'] == item.ids[1]


def test_detail_takeover_requires_claim_and_first_start_requires_account(pool_setup):
    item = pool_setup
    mark(item.admission, detail())
    with item.admission.connect() as db:
        db.execute('CREATE TABLE investigation_resume_commands(run_id TEXT,state TEXT)')
    item.auth.unregister_crawler_account(item.ids[0])
    item.admission.start('run', 'claim')
    with pytest.raises(AdmissionError, match='执行权'):
        item.admission.start('run', 'wrong')
    with item.admission.connect() as db:
        db.execute("UPDATE task_admissions SET queue_state='QUEUED'")
    with pytest.raises(AdmissionError) as caught:
        item.admission.start('run', 'claim')
    assert caught.value.code == 'CRAWLER_ACCOUNT_FORBIDDEN'


@pytest.mark.parametrize('replace_claim', [False, True])
def test_detail_worker_reentry_keeps_live_lease(store, replace_claim):
    store.admission = SimpleNamespace(enabled=True, for_task=lambda task:
        dict(kind='investigation', payload_json=json.dumps(detail())))
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker.store = store
    calls = []
    def wait(reason):
        if replace_claim:
            with store._connect() as db:
                db.execute("UPDATE investigation_runs SET claim_token='replacement'")
    def pipeline(job, config):
        calls.append(config)
        if len(calls) == 1:
            error = RecoveryDeferred('reconcile_original_attempt')
            error.recovery_runner = SimpleNamespace(wait_for_resume=wait)
            raise error
    worker.execution_adapter = SimpleNamespace(run_pipeline=pipeline,
        get_job_state=lambda job: {'status': 'running', 'control': {}})
    def run():
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
            worker._run_pipeline_with_recovery(SimpleNamespace(id='run'), 'job', detail(), lease)
    if replace_claim:
        with pytest.raises(LeaseLostError):
            run()
        assert len(calls) == 1
    else:
        run()
        assert calls[1]['_resume_action'] == 'resume_crawl'


@pytest.mark.parametrize('triage', ['off', 'select', 'compare'])
def test_detail_confirmation_marker_does_not_depend_on_triage(freeze_stack, content, monkeypatch, triage):
    from backend.audit_agent.config import settings
    from test_temporary_ruleset_execution import command
    from test_unified_draft_configuration import P
    monkeypatch.setattr(settings, 'triage_mode', triage)
    _, draft = detail_draft(freeze_stack, content, True)
    service = freeze_stack['app_service']
    seen = []
    monkeypatch.setattr(service.store.admission, 'enabled', True)
    monkeypatch.setattr(service.store.admission, 'reserve', lambda db, **kw: seen.append(kw))
    run = service.confirm_and_queue(command(draft), principal=P)
    assert collection_recovery_protocol(seen[0]['payload']) == 1
    assert 'collection_recovery_protocol' not in run.confirmed_configuration['execution']


def test_detail_resume_requires_owner(control_stack):
    s = control_stack
    mark(s.store.admission, detail(), s.initial.id)
    with pytest.raises(ValueError, match='授权'):
        s.store.enqueue_local_resume(s.job, action='resume_analysis', request_key='wrong-owner', owner='other')
    assert s.store.enqueue_local_resume(s.job, action='resume_analysis', request_key='owner', owner=s.owner.id)


@pytest.mark.parametrize('changes', [dict(max_notes=2), dict(collection_recovery_protocol=None),
    dict(crawl_mode='search', keyword='query'), dict(crawl_mode=None)])
def test_invalid_detail_resume_cannot_fall_back_to_legacy(control_stack, changes):
    s = control_stack
    # This boundary must use the persisted Run as well as admission, including
    # when a damaged admission no longer says detail. Later Job verification
    # remains responsible for the complete frozen snapshot hash.
    with s.store._connect() as db:
        frozen = json.loads(db.execute('SELECT confirmed_configuration_json FROM investigation_runs WHERE id=?',
                                      (s.initial.id,)).fetchone()[0])
        frozen['execution'].update(crawl_mode='detail', post_url=detail()['post_url'])
        db.execute('UPDATE investigation_runs SET confirmed_configuration_json=? WHERE id=?',
                   (json.dumps(frozen), s.initial.id))
    mark(s.store.admission, detail(**changes), s.initial.id)
    def snapshot():
        with s.store._connect() as db:
            return [list(map(tuple, db.execute('SELECT * FROM ' + table).fetchall()))
                    for table in ('investigation_runs', 'task_admissions', 'investigation_resume_commands')]
    before = snapshot()
    for owner in (s.owner.id, 'other'):
        with pytest.raises(ValueError, match='单帖恢复合同无效'):
            s.store.enqueue_local_resume(s.job, action='resume_analysis', request_key='damaged', owner=owner)
        assert snapshot() == before


@pytest.mark.parametrize('malformed', [None, {'max_notes': 2},
    {'crawl_mode': 'search', 'collection_recovery_protocol': 2}])
def test_detail_resume_prepare_requires_current_admission_claim(control_stack, malformed):
    s = control_stack
    mark(s.store.admission, detail(), s.initial.id)
    s.store.enqueue_local_resume(s.job, action='resume_analysis', request_key='prepare', owner=s.owner.id)
    run = s.store.claim_next('detail-resume')
    assert run is not None
    s.store.admission.start(run.id, run.claim_token)
    if malformed is not None:
        payload = detail(**malformed)
        assert collection_recovery_protocol(payload) is None
        mark(s.store.admission, payload, run.id)
    prepared = []
    with s.store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET execution_token='replaced' WHERE task_id=?", (run.id,))
    with pytest.raises(LeaseLostError):
        s.store.take_local_resume(run.id, run.claim_token, start=True, prepare=lambda: prepared.append(True))
    assert prepared == []
    with s.store.admission.connect() as db:
        db.execute("UPDATE task_admissions SET execution_token=? WHERE task_id=?", (run.claim_token, run.id))
    s.store.take_local_resume(run.id, run.claim_token, start=True, prepare=lambda: prepared.append(True))
    assert prepared == [True]


@pytest.fixture
def detail_control(control_stack, monkeypatch):
    """Control routing fixture only; frozen hashes are covered by integration tests."""
    s = control_stack
    from backend.investigation_creation import worker as worker_module
    from backend.investigation_creation.contracts import ResolvedExecutionConfiguration
    original_snapshot = worker_module.parse_confirmed_configuration_snapshot(s.initial.confirmed_configuration)
    frozen = json.loads(json.dumps(s.initial.confirmed_configuration))
    frozen['execution'].update({k: v for k, v in detail().items() if k != 'collection_recovery_protocol'})
    frozen['execution'].pop('geographic_plan', None)
    with s.store._connect() as db:
        db.execute('UPDATE investigation_runs SET confirmed_configuration_json=? WHERE id=?',
                   (json.dumps(frozen), s.initial.id))
    # The inherited fixture is v1; isolate its parser at this control-test seam.
    # Production v4 freezing and verification are exercised by separate integration tests.
    snapshot = original_snapshot.model_copy(update={
        'execution': ResolvedExecutionConfiguration.model_validate(frozen['execution'])})
    monkeypatch.setattr(worker_module, 'parse_confirmed_configuration_snapshot', lambda value: snapshot)
    mark(s.store.admission, dict(frozen['execution'], collection_recovery_protocol=1), s.initial.id)
    s.jobs.update(s.job, crawl_mode='detail', post_url=detail()['post_url'])
    return s


@pytest.mark.parametrize('control_stack', [1], indirect=True)
@pytest.mark.parametrize('auth_mode', ['required', 'disabled'])
@pytest.mark.parametrize('action', ['resume_crawl', 'resume_analysis', 'backfill_analysis', 'finish_collection'])
def test_detail_control_queues_idempotent_owned_resume(detail_control, monkeypatch, auth_mode, action):
    from backend.audit_agent.config import settings
    s = detail_control
    monkeypatch.setattr(settings, 'app_auth_mode', auth_mode)
    assert s.store.admission.for_task(s.initial.id)['queue_state'] == 'HELD'
    assert s.api(action)['recovery_status'] == 'queued'
    assert s.api(action)['recovery_status'] == 'queued'
    assert s.store.admission.for_task(s.initial.id)['queue_state'] == 'QUEUED'
    if auth_mode == 'disabled':
        # API dispatch only: this fixture retains an auth-enabled AdmissionStore.
        with s.store._connect() as db:
            assert db.execute('SELECT COUNT(*) FROM investigation_resume_commands').fetchone()[0] == 1
        assert not s.calls
        return
    result = s.worker.run_once()
    assert result.id == s.initial.id
    assert len(s.calls) == 1 and s.calls[0][1]['_resume_action'] == action, (result.error_code, result.error_message)
    with s.store._connect() as db:
        commands = db.execute('SELECT * FROM investigation_resume_commands').fetchall()
    assert len(commands) == 1 and commands[0]['state'] == 'finished'


@pytest.mark.parametrize('control_stack', [1], indirect=True)
def test_detail_control_cancelled_queue_never_executes(detail_control):
    s = detail_control
    s.api('resume_analysis')
    s.api('stop_all', key='cancel-detail')
    assert s.worker.run_once() is None
    assert not s.calls
    assert s.store.admission.for_task(s.initial.id)['decision'] == 'CANCELLED'


@pytest.mark.parametrize('control_stack', [1], indirect=True)
@pytest.mark.parametrize('auth_mode', ['required', 'disabled'])
def test_detail_control_invalid_marker_fails_closed(detail_control, monkeypatch, auth_mode):
    from fastapi import HTTPException
    from backend.audit_agent.config import settings
    s = detail_control
    monkeypatch.setattr(settings, 'app_auth_mode', auth_mode)
    mark(s.store.admission, detail(collection_recovery_protocol=True), s.initial.id)
    with pytest.raises(HTTPException) as error:
        s.api('resume_crawl')
    assert error.value.status_code == 409
    assert not s.calls
    with s.store._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_resume_commands').fetchone()[0] == 0
