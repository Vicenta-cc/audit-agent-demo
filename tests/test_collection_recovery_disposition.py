"""Chronology and decision/retry atomicity use the real fenced Run database."""
import json
import sqlite3

import pytest

from backend.audit_agent.collection_recovery import Action
from backend.audit_agent.collection_recovery_store import RecoveryBlocked, RecoveryCommitUnknown, RecoveryConflict
from tests.test_collection_recovery_store import ledger, replace_claim, settle
from tests.test_collection_recovery_work_binding import prepare, record


def failed(store, attempt='attempt', account='A'):
    prepare(store,attempt,account)
    record(store,attempt,success=False,token='result-'+attempt)
    settle(store,attempt,token='settle-'+attempt)


def test_sequence_is_durable_launch_order_not_uuid_or_clock(ledger):
    failed(ledger,'ffff')
    failed(ledger,'0000','B')
    state=ledger.snapshot()
    assert list(state['attempts'])==['0000','ffff']
    assert state['attempts']['ffff']['sequence']==1
    assert state['attempts']['0000']['sequence']==2
    assert state['launches']==2


@pytest.mark.parametrize('sequence',[None,0,2,999])
def test_prepare_rejects_missing_or_noncontiguous_sequence(ledger,sequence):
    failed(ledger)
    state=ledger.snapshot()
    if sequence is None:state['attempts']['attempt'].pop('sequence')
    else:state['attempts']['attempt']['sequence']=sequence
    with sqlite3.connect(ledger.db_path) as db:
        db.execute('UPDATE collection_recovery_runs SET state=?',(json.dumps(state),))
    with pytest.raises(RecoveryBlocked):prepare(ledger,'next','B')
    assert ledger.snapshot()['launches']==1


def test_disposition_retry_charge_is_atomic_idempotent_across_claims(ledger):
    failed(ledger)
    result=ledger.record_disposition('decision','attempt',action=Action.RETRY_CURRENT,reason='local')
    assert result['action']=='retry_current'
    new=replace_claim(ledger)
    assert new.record_disposition('decision','attempt',action=Action.RETRY_CURRENT,reason='local')['replayed']
    # A different event token cannot increment the same attempt's charge twice.
    new.record_disposition('alias','attempt',action=Action.RETRY_CURRENT,reason='local')
    state=new.snapshot()
    assert state['local_retries']==1 and list(state['incidents'].values())==[1]
    with pytest.raises(RecoveryConflict):
        new.record_disposition('changed','attempt',action=Action.SWITCH_ACCOUNT,reason='different')
    assert new.snapshot()['local_retries']==1


def test_unknown_decision_commit_reconciles_original_token_without_second_charge(ledger,monkeypatch):
    failed(ledger)
    commit=ledger._commit
    def unknown(db):
        commit(db)
        raise RuntimeError('lost reply')
    monkeypatch.setattr(ledger,'_commit',unknown)
    with pytest.raises(RecoveryCommitUnknown) as error:
        ledger.record_disposition('decision','attempt',action=Action.RETRY_CURRENT,reason='local')
    receipt=ledger.receipt(error.value.operation_token,error.value.payload_hash)
    assert receipt['action']=='retry_current' and receipt['replayed']
    monkeypatch.setattr(ledger,'_commit',commit)
    ledger.record_disposition('decision','attempt',action=Action.RETRY_CURRENT,reason='local')
    assert ledger.snapshot()['local_retries']==1


def test_disposition_refuses_pending_or_successful_read(ledger):
    prepare(ledger)
    with pytest.raises(RecoveryBlocked):
        ledger.record_disposition('decision','attempt',action=Action.RETRY_CURRENT,reason='local')
    record(ledger)
    settle(ledger)
    with pytest.raises(RecoveryBlocked):
        ledger.record_disposition('decision','attempt',action=Action.RETRY_CURRENT,reason='local')
    assert ledger.snapshot()['local_retries']==0
