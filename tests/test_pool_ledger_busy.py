"""Native reader contention through pool-owned ledger callsites."""
import time
import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_collection_commit_busy import independent_reader, delete_mode
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred


@pytest.mark.parametrize('operation', ['wait', 'scan'])
def test_pool_native_commit_busy_recovers_exact_mutation(setup, monkeypatch, operation):
    s = setup
    s.pool.ledger_write = s.runner._write
    delete_mode(s)
    reader = independent_reader(s.recovery.db_path)
    reader.__enter__()
    released = False
    def sleep(delay):
        nonlocal released
        if not released:
            time.sleep(.03)
            reader.__exit__(None, None, None)
            released = True
    s.runner.sleep = sleep
    try:
        if operation == 'wait':
            result = s.pool._wait_event('begin', 'account_pool')
            assert not result['deferred']
            assert s.recovery.snapshot()['active_wait'] is not None
        else:
            monkeypatch.setattr(s.accounts, 'available_accounts', lambda platform: [])
            s.pool.sleep = lambda seconds: (_ for _ in ()).throw(RuntimeError('stop after first scan'))
            with pytest.raises(RuntimeError, match='stop after first scan'):
                with s.pool.claim('pool-op'):
                    pytest.fail('empty pool must not acquire')
            assert s.recovery.snapshot()['busy_scans'] == 1
        assert s.recovery.snapshot()['wait_used_ms'] >= 25
        assert s.recovery.snapshot()['launches'] == 0
    finally:
        if not released:
            reader.__exit__(None, None, None)


def test_unknown_pool_progress_keeps_identity_and_blocks_read(setup, monkeypatch):
    s = setup
    s.pool.ledger_write = s.runner._write
    original = s.recovery._commit
    monkeypatch.setattr(s.recovery, '_commit', lambda db: (_ for _ in ()).throw(RuntimeError('lost acknowledgement')))
    with pytest.raises(RecoveryDeferred) as stopped:
        s.pool._refresh_progress('start', {'claim': 'offline-refresh'})
    assert stopped.value.reason == 'database_commit_unknown'
    monkeypatch.setattr(s.recovery, '_commit', original)
    intents = s.runner.unknown_intents.read_all()
    assert len(intents) == 1
    assert intents[0]['operation_token'] == 'account-refresh:offline-refresh:start'
    with pytest.raises(RecoveryDeferred):
        s.runner.read('work', 'search', {}, lambda *args: pytest.fail('unresolved progress'))
    assert s.recovery.snapshot()['launches'] == 0


def test_unknown_pool_wait_blocks_delivery_without_wait_receipt(setup, monkeypatch):
    s = setup
    s.pool.ledger_write = s.runner._write
    original = s.recovery._commit
    monkeypatch.setattr(s.recovery, '_commit', lambda db: (_ for _ in ()).throw(RuntimeError('lost acknowledgement')))
    with pytest.raises(RecoveryDeferred) as stopped:
        s.pool._wait_event('begin', 'account_pool')
    assert stopped.value.reason == 'database_wait_commit_unknown'
    monkeypatch.setattr(s.recovery, '_commit', original)
    intents = s.runner.unknown_intents.read_all()
    assert len(intents) == 1
    assert s.recovery.receipt(intents[0]['operation_token'], intents[0]['payload_hash']) is None
    assert s.recovery.snapshot()['active_wait'] is None
    with pytest.raises(RecoveryDeferred):
        s.runner.completed_reads('search')
    from backend.audit_agent.collection_recovery_reporting import read_recovery_summary
    with pytest.raises(RecoveryDeferred):
        read_recovery_summary(s.recovery, None, check=lambda: None, busy_root=s.runner.root)
