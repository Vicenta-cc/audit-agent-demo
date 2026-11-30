"""Business-only progress survives takeover; stale writers cannot replace it."""
from dataclasses import asdict
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from backend.audit_agent.ordinary_recovery_progress import OrdinaryRecoveryProgress, ProgressConflict
from backend.audit_agent.triage import CandidateScore
from backend.investigation_creation.errors import LeaseLostError
from backend.investigation_creation.execution_health import health_context


@pytest.fixture
def setup(tmp_path):
    db = tmp_path / 'runs.db'
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE investigation_runs(id TEXT,claim_token TEXT,status TEXT)')
        c.execute("INSERT INTO investigation_runs VALUES('run','old','RUNNING')")
    health = SimpleNamespace(run_id='run', claim_token='old', store=SimpleNamespace(db_path=db),
                             deadline=time.monotonic()+60, check=lambda: None)
    return (tmp_path / 'private').resolve(), health


def journal(setup, contract=None):
    root, health = setup
    return OrdinaryRecoveryProgress(root, 'run', 'job', health, contract or {'keywords': ['cat'], 'limit': 20})


def state(**changes):
    result = dict(ranked=[CandidateScore('note:1', 1, 300, 'high', 'reason',
                      hits=[{'term':'cat'}], model={'score': 3}, model_risk=3)],
                  scored=1, strategy='triage', failed_picks=set(), completed=False)
    result.update(changes)
    return result


def test_contract_creation_and_exact_resume(setup):
    root, health = setup
    assert OrdinaryRecoveryProgress.read_contract(root, 'run', 'job', health) is None
    assert not root.exists()
    p = journal(setup)
    assert OrdinaryRecoveryProgress.read_contract(root, 'run', 'job', health) == p.contract
    assert journal(setup).load_keyword(0, 'cat') is None
    with pytest.raises(ProgressConflict):
        journal(setup, {'keywords': ['cat'], 'limit': 21})


def test_roundtrip_preserves_score_and_business_outcomes(setup):
    p = journal(setup)
    initial = state(failed_picks={'note:1'})
    p.save_keyword(0, 'cat', initial)
    loaded = journal(setup).load_keyword(0, 'cat')
    assert isinstance(loaded['ranked'][0], CandidateScore)
    assert asdict(loaded['ranked'][0]) == asdict(initial['ranked'][0])
    assert loaded['failed_picks'] == {'note:1'} and not loaded['completed']
    p.save_keyword(0, 'cat', state(completed=True, clean_skipped=True, previously_audited=True))
    loaded = p.load_keyword(0, 'cat')
    assert loaded['clean_skipped'] and loaded['previously_audited']
    p.save_keyword(0, 'cat', loaded)
    with pytest.raises(ProgressConflict):
        p.save_keyword(0, 'cat', initial)


def test_actual_claim_takeover_fences_stale_save_and_read(setup):
    root, health = setup
    p = journal(setup); p.save_keyword(0, 'cat', state())
    original = (root/'keyword-0.json').read_bytes()
    with sqlite3.connect(health.store.db_path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='new'")
    for operation in (lambda: p.save_keyword(0, 'cat', state(completed=True)), lambda: p.load_keyword(0, 'cat')):
        with pytest.raises(LeaseLostError):
            operation()
    assert (root/'keyword-0.json').read_bytes() == original
    new = SimpleNamespace(**{**health.__dict__, 'claim_token':'new'})
    replacement = OrdinaryRecoveryProgress(root, 'run', 'job', new, p.contract)
    replacement.save_keyword(0, 'cat', state(completed=True))
    assert replacement.load_keyword(0, 'cat')['completed']


@pytest.mark.parametrize('field,value', [('version',2),('version',True),('run_id','wrong'),('job_id','wrong'),
    ('contract_hash','wrong'),('keyword','dog'),('index',True),('state_hash','wrong')])
def test_corrupt_keyword_is_never_treated_as_missing_or_overwritten(setup, field, value):
    root, _ = setup
    p=journal(setup);p.save_keyword(0,'cat',state())
    path=root/'keyword-0.json'; data=json.loads(path.read_text());data[field]=value;path.write_text(json.dumps(data))
    for operation in (lambda:p.load_keyword(0,'cat'),lambda:p.save_keyword(0,'cat',state())):
        with pytest.raises(ProgressConflict):operation()


@pytest.mark.parametrize('content', ['{', '{"version":1,"version":1}', 'null', '{"version":NaN}'])
def test_malformed_contract_rejected(setup, content):
    root,_=setup;p=journal(setup);(root/'contract.json').write_text(content)
    with pytest.raises(ProgressConflict):journal(setup)
    with pytest.raises(ProgressConflict):p.save_keyword(0,'cat',state())


@pytest.mark.parametrize('changes', [dict(scored=2),dict(scored=True),dict(failed_picks={'missing'}),
    dict(completed=1),dict(ranked=[{'content_key':'x'}]),dict(clean_skipped=1)])
def test_invalid_business_payload_rejected(setup, changes):
    p=journal(setup)
    with pytest.raises(ProgressConflict):p.save_keyword(0,'cat',state(**changes))


def test_symlinks_and_mismatched_keyword_rejected(setup):
    root, health=setup;p=journal(setup);p.save_keyword(0,'cat',state())
    with pytest.raises(ProgressConflict):p.load_keyword(0,'different')
    linked=root.parent/'linked';linked.symlink_to(root,target_is_directory=True)
    with pytest.raises(ProgressConflict):OrdinaryRecoveryProgress(linked,'run','job',health,p.contract)
    path=root/'keyword-1.json';path.symlink_to(root/'keyword-0.json')
    with pytest.raises(ProgressConflict):p.save_keyword(1,'cat',state())


def test_explicit_health_or_matching_context_required(setup):
    root, health=setup
    with pytest.raises(ProgressConflict):OrdinaryRecoveryProgress(root,'run','job',None,{})
    with health_context(health):
        p=OrdinaryRecoveryProgress(root,'run','job',None,{})
        assert p.health is health
        with pytest.raises(ProgressConflict):
            OrdinaryRecoveryProgress(root,'different','job',health,{})


def test_publish_holds_claim_during_rename(setup, monkeypatch):
    import backend.audit_agent.ordinary_recovery_progress as module
    root, health=setup;p=journal(setup);publish=module.publish_json;observed=[]
    def checked(*args,**kwargs):
        with sqlite3.connect(health.store.db_path,timeout=0) as db:
            with pytest.raises(sqlite3.OperationalError) as error:
                db.execute("UPDATE investigation_runs SET claim_token='new'")
            observed.append(error.value.sqlite_errorcode)
        return publish(*args,**kwargs)
    monkeypatch.setattr(module,'publish_json',checked)
    p.save_keyword(0,'cat',state())
    assert observed==[sqlite3.SQLITE_BUSY]


def test_credentials_forbidden(setup):
    with pytest.raises(ProgressConflict):journal(setup,{'nested':{'cookie':'secret'}})
    p=journal(setup)
    with pytest.raises(ProgressConflict):
        p.save_keyword(0,'cat',state(ranked=[CandidateScore('note:1',1,1,'high','ok',model={'authorization':'secret'})]))


def test_missing_contract_never_adopts_existing_progress(setup):
    root,health=setup;p=journal(setup);p.save_keyword(0,'cat',state())
    (root/'contract.json').unlink()
    with pytest.raises(ProgressConflict):journal(setup)
    with pytest.raises(ProgressConflict):OrdinaryRecoveryProgress.read_contract(root,'run','job',health)


def test_lost_publish_ack_requires_validated_load(setup, monkeypatch):
    import backend.audit_agent.ordinary_recovery_progress as module
    p=journal(setup);publish=module.publish_json
    def uncertain(*args,**kwargs):
        publish(*args,**kwargs)
        raise OSError('rename acknowledgement lost')
    monkeypatch.setattr(module,'publish_json',uncertain)
    with pytest.raises(OSError):p.save_keyword(0,'cat',state())
    loaded=p.load_keyword(0,'cat')
    assert loaded['ranked'][0].content_key=='note:1' and not loaded['completed']
