"""Local WAIT retains real ledger identity, native locks and producer receipts."""
from contextlib import contextmanager
import sqlite3
import time

import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS, AUTH
from tests.test_cleanup_renewal_isolation import independent_writer
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred


@pytest.fixture(autouse=True)
def local_freeze(monkeypatch):
    freeze = CollectionRecoveryStore.freeze
    monkeypatch.setattr(CollectionRecoveryStore, 'freeze',
        lambda self, token, plan, **kw: freeze(self, token, plan, wait_policy='claim_local_v1'))


@pytest.fixture
def local(setup):
    s = setup
    s.runner.sleep = time.sleep
    s.runner.activate_wait_policy('claim_local_v1')
    s.pool.ledger_write = s.runner._write
    s.pool.wait_event = s.runner.wait_event
    s.pool.wait_active = s.runner.wait_active
    s.pool.wait_pause = s.runner.wait_pause
    s.pool.retry_check = s.runner.retry_check
    return s


def test_busy_retry_original_token_without_wait_ledger(local):
    s = local
    writer = independent_writer(s.recovery.db_path)
    writer.__enter__()
    released = False
    original_sleep = s.runner.local_wait._sleep
    def sleep(seconds):
        nonlocal released
        if not released:
            time.sleep(.04)
            writer.__exit__(None, None, None)
            released = True
        original_sleep(seconds)
    s.runner.local_wait._sleep = sleep
    try:
        result = s.runner._write(s.recovery.record_busy_scan, 'same-token')
    finally:
        if not released:
            writer.__exit__(None, None, None)
    assert result['busy_scans'] == 1
    assert s.runner._write(s.recovery.record_busy_scan, 'same-token')['replayed']
    state = s.recovery.snapshot()
    assert state['busy_scans'] == 1 and state['wait_used_ms'] == 0
    assert state['active_wait'] is None and s.runner.local_wait.used_ms >= 40
    assert s.runner.busy_intents.read_all() == []
    with sqlite3.connect(s.recovery.db_path) as db:
        tokens = [r[0] for r in db.execute('SELECT token FROM collection_recovery_receipts')]
    assert not any(t.startswith('busy-wait:') for t in tokens)


def test_rotation_runner_rebuild_preserves_local_allowance_and_completed_result(local):
    s = local
    s.runner.wait_event('begin', 'account_pool')
    s.runner.wait_pause(.02)
    s.runner.wait_event('end', 'account_pool')
    used = s.runner.local_wait.used_ms
    result = s.runner.read('term', 'search', {}, producer(s, [AUTH, AUTH, SUCCESS]))
    assert len(set(s.calls)) == 3 and result.contents == [{'id':'one'}]
    replacement = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, wait_policy='claim_local_v1')
    assert replacement.local_wait is s.runner.local_wait
    assert replacement.local_wait.used_ms >= used
    assert replacement.read('term', 'search', {}, producer(s, [SUCCESS])).contents == result.contents
    assert len(s.calls) == 3
    state = s.recovery.snapshot()
    assert state['launches'] == 3 and state['auth_failures'] == 2 and state['wait_used_ms'] == 0


@pytest.mark.parametrize('committed', [False, True])
def test_unknown_commit_is_not_reexecuted(local, monkeypatch, committed):
    s = local
    calls = []
    def commit(db):
        calls.append(True)
        if committed:
            db.commit()
        raise sqlite3.OperationalError('lost acknowledgement')
    monkeypatch.setattr(s.recovery, '_commit', commit)
    if committed:
        result = s.runner._write(s.recovery.record_busy_scan, 'unknown-original')
        assert result['replayed'] and result['launch_allowed'] is False
    else:
        with pytest.raises(RecoveryDeferred) as caught:
            s.runner._write(s.recovery.record_busy_scan, 'unknown-original')
        assert caught.value.reason == 'database_commit_unknown'
        assert not s.runner._unknowns_resolved()
    assert len(calls) == 1 and s.runner.busy_intents.read_all() == []
    assert len(s.runner.unknown_intents.read_all()) == 1
    assert s.recovery.snapshot()['busy_scans'] == int(committed)


@pytest.mark.parametrize('boundary', ['wait_limit', 'claim_lost'])
def test_prepare_commit_does_not_bypass_final_launch_check(local, monkeypatch, boundary):
    from backend.audit_agent.collection_wait import RecoveryWaitExhausted
    from backend.investigation_creation.errors import LeaseLostError
    s = local
    original = s.recovery.prepare
    def prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        if boundary == 'wait_limit':
            s.runner.local_wait._used_seconds = s.runner.local_wait.limit_ms / 1000
        else:
            with sqlite3.connect(s.recovery.db_path) as db:
                db.execute("UPDATE investigation_runs SET claim_token='other'")
        return result
    monkeypatch.setattr(s.recovery, 'prepare', prepare)
    with pytest.raises((RecoveryDeferred, LeaseLostError)):
        s.runner.read('term', 'search', {}, producer(s, [SUCCESS]))
    assert s.calls == []
    state = s.recovery._snapshot()
    assert state['launches'] == 1
    assert all(a['status'] == 'pending' for a in state['attempts'].values())


def test_persistent_native_writer_defers_without_refilling_or_mutating(local):
    s = local
    s.runner.local_wait.limit_ms = 30
    start = time.monotonic()
    with independent_writer(s.recovery.db_path), pytest.raises(RecoveryDeferred) as caught:
        s.runner._write(s.recovery.record_busy_scan, 'permanent-lock')
    assert caught.value.reason == 'wait_budget_exhausted'
    assert time.monotonic() - start < 2
    assert s.recovery._snapshot()['busy_scans'] == 0
    assert s.runner.local_wait.remaining_ms == 0
    assert s.runner.busy_intents.read_all() == []
    replacement = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, wait_policy='claim_local_v1')
    assert replacement.local_wait is s.runner.local_wait
    with pytest.raises(RecoveryDeferred):
        replacement._write(s.recovery.record_busy_scan, 'permanent-lock')
    assert s.recovery._snapshot()['busy_scans'] == 0


def test_successful_read_then_persistent_commit_lock_retains_original_evidence(local, monkeypatch):
    s = local
    s.runner.local_wait.limit_ms = 30
    original = s.recovery.record_read_result
    writer = independent_writer(s.recovery.db_path)
    held = []
    def record(*args, **kwargs):
        if not held:
            writer.__enter__()
            held.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(s.recovery, 'record_read_result', record)
    try:
        with pytest.raises(RecoveryDeferred) as caught:
            s.runner.read('term', 'search', {}, producer(s, [SUCCESS]))
        assert caught.value.reason == 'wait_budget_exhausted'
    finally:
        if held:
            writer.__exit__(None, None, None)
    state = s.recovery._snapshot()
    assert len(s.calls) == state['launches'] == 1
    attempt_id, attempt = next(iter(state['attempts'].items()))
    assert attempt['status'] == 'pending'
    assert (s.runner.root / attempt_id / 'result.json').is_file()
    assert (s.runner.root / attempt_id / 'terminal.json').is_file()
    assert s.accounts.pending_account_operations(s.calls[0])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('term', 'search', {}, producer(s, [SUCCESS]))
    assert len(s.calls) == 1


def test_background_wait_scope_does_not_veto_prepared_read(local):
    s = local
    with s.runner.local_wait.scope('background_claim_check'):
        result = s.runner.read('term', 'search', {}, producer(s, [SUCCESS]))
    assert result.contents == [{'id': 'one'}]
    assert len(s.issued) == 1 and len(s.calls) == 1
    assert s.runner.local_wait.used_ms >= 0
