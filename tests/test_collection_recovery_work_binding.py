"""S4 durable work identity and terminal READ evidence; isolated SQLite only."""
from copy import deepcopy
import hashlib
import json
import sqlite3
import subprocess
import sys

import pytest

from backend.audit_agent.collection_recovery import Effect, Outcome
from backend.audit_agent.collection_recovery_store import RecoveryBlocked, RecoveryConflict, RecoveryCommitUnknown
from tests.test_collection_recovery_store import ledger, replace_claim, settle


def bind(store, descriptor=None):
    return store.bind_work('bind', work_id='word-1', descriptor=descriptor or {'keyword': '猫', 'limit': 20})['payload_hash']


def prepare(store, token='attempt', account='A', **changes):
    args = dict(account_id=account, auth_generation='g1', route_id='route-' + account,
                incident_id='i', phase='search', effect=Effect.READ, now_ms=100,
                work_id='word-1', payload_hash=bind(store), account_operation_token='op-' + token)
    args.update(changes)
    return store.prepare(token, **args)


def receipt(store, attempt='attempt', success=True):
    a = store.snapshot()['attempts'][attempt]
    return dict(version=1, identity=dict(operation_token=a['account_operation_token'],
        account_id=a['account_id'], phase=a['phase'], attempt_id=attempt, payload_hash=a['payload_hash']),
        status='success' if success else 'failed', kind='empty' if success else 'auth_invalid',
        scope='unknown' if success else 'account', code='READ_COMPLETE' if success else 'AUTH_INVALID',
        cleanup_complete=True, producer_phase='search', internal_startup_retries=0, effect='read')


def record(store, attempt='attempt', success=True, token='result', **changes):
    args = dict(receipt=receipt(store, attempt, success), output_ref='outputs/read.json', output_sha256='a'*64)
    args.update(changes)
    return store.record_read_result(token, attempt, **args)


def test_canonical_work_binding_is_immutable_and_survives_claim(ledger):
    value = bind(ledger)
    assert value == hashlib.sha256(json.dumps({'keyword': '猫', 'limit': 20}, sort_keys=True,
        separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
    new = replace_claim(ledger)
    assert new.bind_work('equivalent', work_id='word-1', descriptor={'limit': 20, 'keyword': '猫'})['payload_hash'] == value
    with pytest.raises(RecoveryConflict):
        new.bind_work('changed', work_id='word-1', descriptor={'keyword': '狗'})
    assert new.snapshot()['works']['word-1']['payload_hash'] == value
    with pytest.raises(ValueError):
        new.bind_work('secret', work_id='bad', descriptor={'nested': [{'cookie': 'hidden'}]})


@pytest.mark.parametrize('changes', [dict(work_id=None), dict(payload_hash=None), dict(account_operation_token=None), dict(effect=Effect.MUTATION)])
def test_bound_attempt_requires_all_read_links(ledger, changes):
    with pytest.raises(ValueError):
        prepare(ledger, **changes)


def test_hash_and_immutable_timestamp_are_checked(ledger):
    with pytest.raises(RecoveryConflict):
        prepare(ledger, payload_hash='wrong')
    assert prepare(ledger)['launch_allowed']
    assert not prepare(ledger)['launch_allowed']
    with pytest.raises(RecoveryConflict):
        prepare(ledger, now_ms=101)
    assert ledger.snapshot()['launches'] == 1


def test_success_without_delivery_blocks_new_producer_and_requires_settlement(ledger):
    prepare(ledger)
    with pytest.raises(RecoveryBlocked):
        settle(ledger)
    record(ledger)
    assert ledger.snapshot()['attempts']['attempt']['status'] == 'pending'
    new = replace_claim(ledger)
    with pytest.raises(RecoveryBlocked):
        prepare(new, 'second', 'B')
    settle(new)
    with pytest.raises(RecoveryBlocked):
        prepare(new, 'second', 'B')
    assert record(new)['replayed']
    assert new.snapshot()['launches'] == 1


def test_failed_result_allows_new_identity_only_after_settlement(ledger):
    prepare(ledger)
    old = deepcopy(ledger.snapshot()['attempts']['attempt'])
    record(ledger, success=False)
    with pytest.raises(RecoveryBlocked):
        prepare(ledger, 'second', 'B')
    settle(ledger)
    prepare(ledger, 'second', 'B')
    saved = ledger.snapshot()['attempts']
    assert all(saved['attempt'][k] == v for k, v in old.items() if k not in {'status', 'outcome'})
    assert saved['second']['account_id'] == 'B'
    assert saved['second']['account_operation_token'] != old['account_operation_token']


@pytest.mark.parametrize('field', ['operation_token', 'account_id', 'phase', 'attempt_id', 'payload_hash'])
def test_result_identity_must_match_actual_attempt(ledger, field):
    prepare(ledger)
    r = receipt(ledger)
    r['identity'][field] = 'wrong'
    with pytest.raises(RecoveryConflict):
        record(ledger, receipt=r)
    assert 'read_result' not in ledger.snapshot()['attempts']['attempt']


@pytest.mark.parametrize('changes', [dict(effect='mutation'), dict(kind='unknown'), dict(kind='unknown_result'),
    dict(kind='sqlite_busy'), dict(cleanup_complete=False), dict(internal_startup_retries=1),
    dict(status='failed'), dict(code='wrong'), dict(version=True)])
def test_reject_unknown_or_inconsistent_terminal_receipt(ledger, changes):
    prepare(ledger)
    r = receipt(ledger); r.update(changes)
    with pytest.raises(ValueError):
        record(ledger, receipt=r)


def test_result_is_immutable_and_cannot_be_abandoned(ledger):
    prepare(ledger)
    record(ledger)
    with pytest.raises(RecoveryConflict):
        record(ledger, token='changed', output_sha256='b'*64)
    with pytest.raises(RecoveryConflict):
        ledger.settle('abandon', 'attempt', outcome=Outcome.UNKNOWN, evidence_ref='proof',
            old_operation_ended=True, reconciled=True, abandon=True)


def test_unknown_result_commit_reconciles_exact_receipt(ledger, monkeypatch):
    prepare(ledger)
    def commit(db):
        db.commit()
        raise sqlite3.OperationalError('ack lost')
    monkeypatch.setattr(ledger, '_commit', commit)
    with pytest.raises(RecoveryCommitUnknown) as error:
        record(ledger)
    result = ledger.receipt(error.value.operation_token, error.value.payload_hash)
    assert result['read_result']['receipt']['status'] == 'success'
    assert not result['launch_allowed']


def test_independent_process_crash_retains_success_without_relaunch(ledger):
    prepare(ledger)
    code = '''import json,os,sys
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
s=CollectionRecoveryStore(sys.argv[1],'run','old',local_health_check=lambda:None)
def commit(db):
 db.commit();os._exit(0)
s._commit=commit
s.record_read_result('crash','attempt',receipt=json.loads(sys.argv[2]),output_ref='out',output_sha256='a'*64)
'''
    child = subprocess.run([sys.executable, '-c', code, str(ledger.db_path), json.dumps(receipt(ledger))],
                           capture_output=True, text=True, timeout=10)
    assert child.returncode == 0, child.stderr
    settle(ledger)
    with pytest.raises(RecoveryBlocked):
        prepare(ledger, 'after-crash', 'B')
