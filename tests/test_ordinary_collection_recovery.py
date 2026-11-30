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
