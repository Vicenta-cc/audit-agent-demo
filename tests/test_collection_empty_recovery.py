import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_collection_local_wait_runner import local, local_freeze
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred, CollectionRecoveryRunner

@pytest.mark.parametrize('phase', ['search','detail'])
def test_empty_retries_current_then_b_then_c_without_forging_receipts(local, phase):
    s=local
    success=producer(s,[SUCCESS])
    def read(*args):
        output=success(*args)
        if len(s.calls)<5: output.contents=[]
        return output
    output=s.runner.read('unit',phase,{},read)
    assert output.contents
    assert s.calls[0]==s.calls[1] and s.calls[2]==s.calls[3]
    assert len(set(s.calls))==3
    state=s.recovery.snapshot()
    assert state['launches']==5 and state['local_retries']==2
    attempts=list(state['attempts'].values())
    assert sum(a['read_result']['empty_output'] for a in attempts)==4
    assert all(a['read_result']['receipt']['status']=='success' for a in attempts)
    assert len(s.runner.completed_reads(phase))==1
    rebuilt=CollectionRecoveryRunner(s.pool,s.recovery,s.health,s.runner.root,s.route,s.health.checkpoint,wait_policy='claim_local_v1')
    assert rebuilt.read('unit',phase,{},read).contents==output.contents
    assert len(s.calls)==5

def test_all_empty_is_bounded_and_not_completed(local):
    s=local; success=producer(s,[SUCCESS])
    def read(*args):
        output=success(*args);output.contents=[];return output
    with pytest.raises(RecoveryDeferred):s.runner.read('unit','search',{},read)
    assert len(s.calls)==6
    assert s.recovery.snapshot()['local_retries']==3
    assert s.runner.completed_reads('search')==[]
