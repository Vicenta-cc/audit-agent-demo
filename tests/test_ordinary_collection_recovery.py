"""Factory contract freezing only; no Route, browser, platform or scoring calls."""
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from test_on_demand_accounts import pool_setup
from backend.audit_agent import ordinary_collection_recovery as module
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.ordinary_recovery_progress import ProgressConflict
from backend.task_admission import resources
from backend.task_admission.store import AdmissionError
from backend.investigation_creation.errors import LeaseLostError


@pytest.fixture
def setup(pool_setup,tmp_path,monkeypatch):
    s=pool_setup
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
        db.execute('UPDATE task_admissions SET payload_json=?',(json.dumps(dict(platform='dy',crawl_mode='search',collection_recovery_protocol=1)),))
    s.health.deadline=time.monotonic()+60
    s.crawler_root=tmp_path/'crawler'
    (s.crawler_root/'config').mkdir(parents=True)
    (s.crawler_root/'config/dy_config.py').write_text('raise RuntimeError("must not import")\nDY_PAGE_LOAD_RETRIES = 2\n')
    s.pipeline=SimpleNamespace(job_id='job',_admission_execution=(s.admission,'run','claim'),_execution_health=s.health,
        crawler=SimpleNamespace(account_store=s.accounts,media_crawler_dir=s.crawler_root),
        _recovery_route_operation=lambda *a: (_ for _ in ()).throw(AssertionError('no Route expected')))
    s.request=SimpleNamespace(platform='dy',crawl_mode='search',keyword='cat, dog,cat',max_notes=2,max_comments=10,
        collect_comments=True,collect_media=True,max_items_per_minute=5,get_sub_comment=False,
        search_sort='general',library_ids=['library'],lexicon_category='category',prompt_profile_snapshot={'version':'one'})
    s.root=(tmp_path/'results').resolve()
    monkeypatch.setattr(resources.settings,'triage_mode','select')
    monkeypatch.setattr(resources.settings,'triage_candidates_per_keyword',10)
    monkeypatch.setattr(resources.settings,'triage_candidate_comments',5)
    monkeypatch.setattr(resources.settings,'triage_official_verify_patterns',['official'])
    s.call=lambda: module.create_ordinary_recovery(s.pipeline,s.request,s.root,1,3,2,s.ids[0],s.health.checkpoint,None,None)
    return s


def test_freezes_real_eligible_pool_including_busy_without_preleasing(setup):
    s=setup
    with resources.account_lease('dy',s.ids[1],account_store=s.accounts) as held:
        assert held
        runner,progress,contract=s.call()
    assert contract['terms']==['cat','dog']
    assert contract['startup_retries']==2
    assert contract['budget_plan']['work_units']==6
    assert set(contract['budget_plan']['eligible_accounts'])==set(s.ids)
    state=runner.recovery.snapshot()
    assert state['launch_limit']==54 and state['launches']==0
    assert state['plan']['wait_limit_ms']==3600000
    assert runner.root==s.root/'ordinary_recovery/reads'
    assert progress.root==s.root/'ordinary_recovery/progress'
    assert runner.probe_shared == runner.probe_shared_transport
    assert runner.recovery.local_health_check==s.health.check
    assert runner.pool.accounts is s.accounts


def test_resume_uses_frozen_settings_plan_and_no_rescan(setup,monkeypatch):
    s=setup
    first=s.call()[2]
    monkeypatch.setattr(resources.settings,'triage_mode','off')
    monkeypatch.setattr(resources.settings,'triage_candidates_per_keyword',999)
    monkeypatch.setattr(resources.settings,'triage_candidate_comments',999)
    monkeypatch.setattr(resources.settings,'triage_official_verify_patterns',['changed'])
    monkeypatch.setattr(resources.settings,'triage_model','changed-model')
    monkeypatch.setattr(resources.settings,'triage_rule_score_high',9999)
    (s.crawler_root/'config/dy_config.py').write_text('DY_PAGE_LOAD_RETRIES = 999')
    monkeypatch.setattr(s.accounts,'available_accounts',lambda *a: (_ for _ in ()).throw(AssertionError('must not recompute P')))
    assert s.call()[2]==first
    assert s.recovery.snapshot()['launch_limit']==54


@pytest.mark.parametrize('field,value',[('keyword','other'),('max_notes',3),('max_comments',11),('collect_media',False),('prompt_profile_snapshot',{'version':'two'})])
def test_resume_rejects_business_change(setup,field,value):
    s=setup;s.call();setattr(s.request,field,value)
    with pytest.raises(ValueError,match='business contract changed'):
        s.call()
    assert s.recovery.snapshot()['launches']==0


def test_pool_snapshot_excludes_unauthorized_accounts(setup):
    s=setup;s.auth.unregister_crawler_account(s.ids[2])
    contract=s.call()[2]
    assert set(contract['budget_plan']['eligible_accounts'])==set(s.ids[:2])


@pytest.mark.parametrize('fault',['marker','health','database','claim'])
def test_requires_exact_run_admission_account_authority(setup,fault):
    s=setup
    if fault=='marker':
        with s.admission.connect() as db: db.execute("UPDATE task_admissions SET payload_json='{}'")
    elif fault=='health': s.pipeline._execution_health=None
    elif fault=='database': s.admission.account_db=s.admission.db_path
    else:
        with s.admission.connect() as db: db.execute("UPDATE investigation_runs SET claim_token='new'")
    with pytest.raises((RecoveryDeferred, AdmissionError, LeaseLostError)): s.call()
    assert not (s.root/'ordinary_recovery/progress/contract.json').exists()


def test_committed_unknown_is_reconciled_by_exact_original_receipt(setup,monkeypatch):
    s=setup
    def uncertain(self,db):
        db.commit()
        raise OSError('lost commit response')
    monkeypatch.setattr(CollectionRecoveryStore,'_commit',uncertain)
    runner,_,_=s.call()
    assert runner.recovery.snapshot()['launches']==0
    assert runner.recovery.snapshot()['launch_limit']==54
    with s.admission.connect() as db:
        assert db.execute('SELECT count(*) FROM collection_recovery_receipts').fetchone()[0]==2


def test_unresolved_freeze_retains_exact_contract_and_never_reads(setup,monkeypatch):
    s=setup
    original=CollectionRecoveryStore._commit
    monkeypatch.setattr(CollectionRecoveryStore,'_commit',lambda self,db: (_ for _ in ()).throw(OSError('unknown')))
    with pytest.raises(RecoveryDeferred) as error:s.call()
    assert error.value.reason=='database_commit_unknown'
    frozen=json.loads((s.root/'ordinary_recovery/progress/contract.json').read_text())['contract']
    assert s.recovery.snapshot() is None
    monkeypatch.setattr(CollectionRecoveryStore,'_commit',original)
    s.auth.unregister_crawler_account(s.ids[2])
    assert s.call()[2]==frozen


def test_database_busy_defers_before_any_read(setup):
    from backend.audit_agent.collection_wait import get_collection_wait_controller
    s=setup
    clock = [0.0]
    controller = get_collection_wait_controller(s.health, s.admission.db_path, 'run', 'claim',
        limit_ms=30, monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    blocker=sqlite3.connect(s.admission.db_path)
    blocker.execute('BEGIN IMMEDIATE')
    try:
        with pytest.raises(RecoveryDeferred):s.call()
    finally:
        blocker.rollback();blocker.close()
    assert controller.used_ms == 30
    # Local accounting never starts a collection READ while database authority is unavailable.
    assert s.recovery.snapshot() is None
    assert not list((s.root/'ordinary_recovery/reads').glob('*/output.json'))


def test_secret_contract_is_never_written(setup):
    s=setup;s.request.prompt_profile_snapshot={'cookie':'secret'}
    with pytest.raises(ProgressConflict):s.call()
    assert not (s.root/'ordinary_recovery/progress/contract.json').exists()
    assert s.recovery.snapshot() is None


def test_nonliteral_retry_setting_never_executes(setup):
    s=setup
    (s.crawler_root/'config/dy_config.py').write_text('DY_PAGE_LOAD_RETRIES = int("2")')
    with pytest.raises(ValueError):s.call()
    # Invalid settings must not start a collection READ.
    assert s.recovery.snapshot() is None
    assert not list((s.root/'ordinary_recovery/reads').glob('*/output.json'))


@pytest.fixture
def creator(setup, monkeypatch):
    s = setup
    s.request = SimpleNamespace(platform='dy', crawl_mode='creator',
        creator_url='https://www.douyin.com/user/MS4wLjABcreator',
        creator_id='https://www.douyin.com/user/MS4wLjABcreator',
        max_notes=1, max_total_notes=3, analyze_limit=3, max_comments=10,
        collect_comments=True, collect_media=True, get_sub_comment=False,
        max_concurrency=2, max_items_per_minute=5)
    s.payload = dict(vars(s.request), collection_recovery_protocol=1)
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(s.payload),))
    (s.crawler_root/'config/dy_config.py').write_text(
        'raise RuntimeError("must not import")\nDY_PAGE_LOAD_RETRIES = 2\n'
        'DY_CREATOR_MAX_PAGES = 4\nDY_CREATOR_MAX_NO_PROGRESS_PAGES = 3\n')
    monkeypatch.setattr(resources.settings, 'triage_mode', 'off')
    return s


def test_creator_freezes_page_and_detail_budget_without_scoring(creator):
    s = creator
    s.auth.unregister_crawler_account(s.ids[2])
    with resources.account_lease('dy', s.ids[1], account_store=s.accounts):
        runner, _, contract = s.call()
    assert contract['creator_id'] == 'MS4wLjABcreator'
    assert contract['creator_url'] == s.request.creator_url
    assert (contract['page_limit'], contract['no_progress_page_limit']) == (4, 3)
    assert contract['budget_plan']['work_units'] == 7
    assert set(contract['budget_plan']['eligible_accounts']) == set(s.ids[:2])
    assert runner.recovery.snapshot()['launch_limit'] == 42
    assert not {'terms', 'candidate_count', 'scoring_settings', 'mode'} & contract.keys()


def test_creator_resume_keeps_frozen_limits_and_pool(creator, monkeypatch):
    s = creator
    first = s.call()[2]
    before = s.recovery.snapshot()
    (s.crawler_root/'config/dy_config.py').write_text('raise RuntimeError("do not reread")')
    monkeypatch.setattr(s.accounts, 'available_accounts', lambda *a: pytest.fail('rescanned pool'))
    monkeypatch.setattr(resources.settings, 'triage_mode', 'compare')
    assert s.call()[2] == first
    assert s.recovery.snapshot() == before


@pytest.mark.parametrize('field,value', [
    ('creator_url', 'https://www.douyin.com/user/other'), ('creator_id', 'other'),
    ('max_notes', 2), ('max_total_notes', 4), ('analyze_limit', 2),
    ('max_comments', 11), ('collect_media', False), ('get_sub_comment', True),
    ('max_concurrency', 3), ('max_items_per_minute', 6),
])
def test_creator_request_cannot_change_admitted_contract(creator, field, value):
    s = creator
    s.call()
    before = s.recovery.snapshot()
    setattr(s.request, field, value)
    with pytest.raises((ValueError, RecoveryDeferred)):
        s.call()
    assert s.recovery.snapshot() == before


def test_creator_old_unmarked_admission_stays_legacy(creator):
    s = creator
    s.payload.pop('collection_recovery_protocol')
    with s.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=?', (json.dumps(s.payload),))
    with pytest.raises(RecoveryDeferred) as caught:
        s.call()
    assert caught.value.reason == 'ordinary_recovery_not_enabled'
    assert s.recovery.snapshot() is None


@pytest.mark.parametrize('name,value', [
    ('DY_CREATOR_MAX_PAGES', '0'), ('DY_CREATOR_MAX_NO_PROGRESS_PAGES', 'True'),
    ('DY_CREATOR_MAX_PAGES', 'int("4")'),
])
def test_creator_page_limits_must_be_positive_literals(creator, name, value):
    s = creator
    path = s.crawler_root/'config/dy_config.py'
    text = path.read_text()
    text = text.replace(f'{name} = ' + ('4' if name.endswith('MAX_PAGES') else '3'), f'{name} = {value}')
    path.write_text(text)
    with pytest.raises(ValueError):
        s.call()
    assert s.recovery.snapshot() is None


def test_creator_effective_concurrency_is_frozen_without_changing_requested_limit(creator):
    s = creator
    s.call = lambda: module.create_ordinary_recovery(s.pipeline, s.request, s.root,
        1, 3, 1, s.ids[0], s.health.checkpoint, None, None)
    contract = s.call()[2]
    assert contract['requested_concurrency'] == 2
    assert contract['crawler_concurrency'] == 1
    before = s.recovery.snapshot()
    with pytest.raises(ValueError, match='business contract changed'):
        module.create_ordinary_recovery(s.pipeline, s.request, s.root,
            1, 3, 2, s.ids[0], s.health.checkpoint, None, None)
    assert s.recovery.snapshot() == before


@pytest.mark.parametrize('fault', [None, 'target', 'page_work', 'detail_work', 'page_budget'])
def test_creator_summary_checks_frozen_target_budget_and_work(creator, monkeypatch, fault):
    import hashlib
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    from backend.task_admission.execution import execution_context
    s = creator
    runner, _, contract = s.call()
    page_work = 'creator:page:' + hashlib.sha256(b'').hexdigest()
    runner.recovery.bind_work('page', work_id=page_work,
        descriptor=dict(phase='creator', input=dict(creator_id=contract['creator_id'],
                                                   cursor='', configuration=contract)))
    runner.recovery.bind_work('detail', work_id='creator:detail:123',
        descriptor=dict(phase='detail', input=dict(creator_id=contract['creator_id'],
            content_key='123', configuration=contract)))
    state = runner.recovery.snapshot()
    configuration = dict(vars(s.request))
    if fault == 'target':
        configuration.update(creator_url='https://www.douyin.com/user/other', creator_id='other')
    elif fault == 'page_work':
        state['works'][page_work]['descriptor']['input']['creator_id'] = 'other'
    elif fault == 'detail_work':
        state['works']['creator:detail:123']['descriptor']['input']['content_key'] = '456'
    elif fault == 'page_budget':
        state['works']['ordinary-contract']['descriptor']['contract']['page_limit'] += 1
    adapter = AuditPipelineExecutionAdapter.__new__(AuditPipelineExecutionAdapter)
    adapter.creation_store = SimpleNamespace(admission=s.admission, db_path=s.admission.db_path)
    adapter.job_store = object()
    adapter.verify_run_job = lambda run: configuration
    monkeypatch.setattr('backend.investigation_creation.execution_health.current_health', lambda: s.health)
    def summary(recovery, job_store, **kwargs):
        kwargs['validate_state'](state)
        return {'checked': True}
    monkeypatch.setattr('backend.audit_agent.collection_recovery_reporting.read_recovery_summary', summary)
    run = SimpleNamespace(id='run', job_id='job', claim_token='claim', owner_principal=s.owners[0])
    with execution_context(s.admission, 'run', 'claim'):
        if fault:
            with pytest.raises(RecoveryDeferred) as caught:
                adapter.collection_recovery_summary(run)
            assert caught.value.reason == 'recovery_summary_reconciliation_required'
        else:
            assert adapter.collection_recovery_summary(run) == {'checked': True}


@pytest.mark.parametrize('fault', [None, 'target', 'protocol'])
def test_creator_preflight_keeps_admission_and_frozen_configuration_equal(creator, monkeypatch, fault):
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    from backend.task_admission.execution import execution_context
    s = creator
    adapter = AuditPipelineExecutionAdapter.__new__(AuditPipelineExecutionAdapter)
    adapter.job_store = SimpleNamespace(get=lambda job: {})
    adapter.crawler_account_store = s.accounts
    providers = []
    adapter._provider_validator = lambda configuration: providers.append(True)
    configuration = dict(vars(s.request))
    monkeypatch.setattr(resources.settings, 'crawler_max_concurrency', 2)
    if fault == 'target':
        configuration.update(creator_url='https://www.douyin.com/user/other', creator_id='other')
    elif fault == 'protocol':
        with s.admission.connect() as db:
            db.execute('UPDATE task_admissions SET payload_json=?',
                       (json.dumps(dict(s.payload, collection_recovery_protocol=2)),))
    with execution_context(s.admission, 'run', 'claim'):
        if fault:
            with pytest.raises(ValueError):
                adapter.validate_m3_configuration(configuration, job_id='job')
            assert not providers
        else:
            adapter.validate_m3_configuration(configuration, job_id='job')
            assert providers == [True]
