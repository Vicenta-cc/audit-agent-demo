"""Exact unknown-mutation identities survive runner recreation; no READ replay."""
import sqlite3
import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_collection_recovery_reconcile import pending
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred


def test_unknown_finish_reconciles_and_releases_wait_without_read(setup, monkeypatch):
    s = setup
    pending(s, 'empty')
    original = s.recovery._commit
    def fail(db):
        raise sqlite3.OperationalError('unknown acknowledgement')
    monkeypatch.setattr(s.recovery, '_commit', fail)
    with pytest.raises(RecoveryDeferred) as error:
        s.runner.reconcile()
    assert error.value.reason == 'database_commit_unknown'
    assert s.runner.unknown_intents.read_all()
    monkeypatch.setattr(s.recovery, '_commit', original)
    # A new controller, with no process-local knowledge, must use exact receipts.
    runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, clock_ms=lambda:s.clock[0], sleep=s.pool.sleep)
    s.recovery.wait('wait-original', event='begin', now_ms=s.clock[0], reason='database_commit_unknown')
    s.clock[0] += 2000
    runner.wait_for_resume('database_commit_unknown')
    state = s.recovery.snapshot()
    assert state['active_wait'] is None and state['wait_used_ms'] == 2000
    assert state['attempts']['attempt']['status'] == 'settled'
    result = runner.read('work', 'search', {}, lambda *a: pytest.fail('must reuse result'))
    assert result.contents == []
    assert state['launches'] == 1


def test_unrelated_unknown_mutation_cannot_resume(setup, monkeypatch):
    s = setup
    original = s.recovery._commit
    monkeypatch.setattr(s.recovery, '_commit', lambda db: (_ for _ in ()).throw(RuntimeError('unknown')))
    with pytest.raises(RecoveryDeferred):
        s.runner._write(s.recovery.record_busy_scan, 'unproved')
    monkeypatch.setattr(s.recovery, '_commit', original)
    s.runner.sleep = lambda delay: s.clock.__setitem__(0, s.clock[0] + 3600000)
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.wait_for_resume('database_commit_unknown')
    assert caught.value.reason == 'wait_budget_exhausted'
    assert s.recovery.snapshot()['busy_scans'] == 0


def test_unknown_diagnostic_does_not_log_exception_contents(setup, monkeypatch, caplog):
    s = setup
    monkeypatch.setattr(s.recovery, '_commit', lambda db: (_ for _ in ()).throw(RuntimeError('secret-cookie')))
    with pytest.raises(RecoveryDeferred):
        s.runner._write(s.recovery.record_busy_scan, 'original')
    assert 'Recovery database outcome unknown' in caplog.text
    assert 'secret-cookie' not in caplog.text


def test_unknown_wait_begin_defers_exact_identity_without_new_wait_or_read(setup, monkeypatch):
    s = setup
    commits = []
    def unknown(db):
        commits.append(True)
        raise RuntimeError('unknown wait commit')
    monkeypatch.setattr(s.recovery, '_commit', unknown)
    s.runner.sleep = lambda delay: pytest.fail('unknown wait has no permission to poll or replay')
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.wait_for_resume('account_pool')
    assert caught.value.reason == 'database_wait_commit_unknown'
    intents = s.runner.unknown_intents.read_all()
    assert len(commits) == len(intents) == 1
    assert s.recovery.receipt(intents[0]['operation_token'], intents[0]['payload_hash']) is None
    assert s.recovery.snapshot()['active_wait'] is None
    assert s.recovery.snapshot()['launches'] == 0


def test_pending_unknown_blocks_new_read_across_controller_restart(setup, monkeypatch):
    s = setup
    original = s.recovery._commit
    monkeypatch.setattr(s.recovery, '_commit', lambda db: (_ for _ in ()).throw(RuntimeError('unknown')))
    with pytest.raises(RecoveryDeferred):
        s.runner._write(s.recovery.record_busy_scan, 'unproved')
    monkeypatch.setattr(s.recovery, '_commit', original)
    runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, clock_ms=lambda:s.clock[0], sleep=s.pool.sleep)
    with pytest.raises(RecoveryDeferred, match='SUPPLEMENT_DEFERRED'):
        runner.read('new', 'search', {}, lambda *a: pytest.fail('unknown cannot launch'))
    with pytest.raises(RecoveryDeferred):
        runner.completed_reads('search')
    assert s.recovery.snapshot()['launches'] == 0
