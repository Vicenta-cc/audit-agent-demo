"""Unknown database mutations cannot disappear from read-only completion checks."""
import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from backend.audit_agent.collection_unknown_intent import make_intent
from backend.audit_agent.collection_recovery_reporting import read_recovery_summary
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred


def publish(s):
    intent = make_intent(s.recovery.run_id,s.recovery.claim_token,'original',
                        s.recovery.fingerprint('busy_scan', {}))
    s.runner.unknown_intents.persist(intent)


@pytest.mark.parametrize('committed',[False,True])
def test_summary_requires_exact_unknown_receipt_without_mutation(setup,monkeypatch,committed):
    s=setup
    publish(s)
    if committed:
        s.recovery.record_busy_scan('original')
    before=s.recovery.snapshot()
    monkeypatch.setattr(s.recovery,'_mutate',lambda *a,**k:pytest.fail('summary must not write'))
    if committed:
        assert read_recovery_summary(s.recovery,None,check=lambda:None,busy_root=s.runner.root)
    else:
        with pytest.raises(RecoveryDeferred):
            read_recovery_summary(s.recovery,None,check=lambda:None,busy_root=s.runner.root)
    assert s.recovery.snapshot()==before


def test_unknown_evidence_arriving_during_summary_defers(setup,monkeypatch):
    s=setup
    snapshot=s.recovery._snapshot
    def racing():
        state=snapshot()
        publish(s)
        return state
    monkeypatch.setattr(s.recovery,'_snapshot',racing)
    with pytest.raises(RecoveryDeferred):
        read_recovery_summary(s.recovery,None,check=lambda:None,busy_root=s.runner.root)


def test_summary_bypasses_runner_read_recovery(setup, monkeypatch):
    s = setup
    publish(s)
    s.recovery.record_busy_scan('original')
    before = s.recovery._snapshot()
    monkeypatch.setattr(s.recovery, 'read_recovery',
                        lambda *args: pytest.fail('summary must not start recovery writes'))
    monkeypatch.setattr(s.recovery, '_mutate',
                        lambda *args, **kwargs: pytest.fail('summary must remain read-only'))
    assert read_recovery_summary(s.recovery, None, check=lambda: None, busy_root=s.runner.root)
    assert s.recovery._snapshot() == before
