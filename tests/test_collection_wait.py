"""Offline claim-local accounting contracts; no runtime resources."""
import json
import sqlite3
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_wait import (
    CollectionWaitController, RecoveryWaitExhausted, bind_on_health,
)
from backend.audit_agent.collection_recovery import BudgetPlan, Effect
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore, RecoveryConflict


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def controller(tmp_path, limit=1000):
    clock = Clock()
    health = SimpleNamespace(check=lambda: None, run_id='run', claim_token='claim')
    wait = bind_on_health(health, db_path=tmp_path / 'db', run_id='run', claim_token='claim',
                          limit_ms=limit, monotonic=clock, sleep=clock.sleep)
    return wait, clock, health


def test_wait_union_idle_and_resource_end_reason(tmp_path):
    wait, clock, _ = controller(tmp_path)
    clock.sleep(500)
    assert wait.used_ms == 0
    wait.event('begin', 'account')
    wait.event('begin', 'cooldown')
    with wait.wait('db'):
        wait.pause(.2)
        assert wait.used_ms == 200
    wait.event('end', 'ready')
    clock.sleep(500)
    assert wait.used_ms == 200 and not wait.active
    wait.ensure_idle()


def test_shared_budget_limit_and_immutable_binding(tmp_path):
    wait, clock, health = controller(tmp_path, 100)
    assert bind_on_health(health, db_path=tmp_path / 'db', run_id='run', claim_token='claim') is wait
    with pytest.raises(ValueError):
        bind_on_health(health, db_path=tmp_path / 'db', run_id='run', claim_token='other')
    with pytest.raises(RecoveryWaitExhausted):
        wait.pause(2)
    assert wait.used_ms == 100 and not wait.active
    fresh = CollectionWaitController(SimpleNamespace(check=lambda: None), tmp_path/'db', 'run', 'new')
    assert fresh.used_ms == 0


def test_read_retry_requires_native_busy_and_closed_proof(tmp_path):
    wait, clock, _ = controller(tmp_path)
    calls = []
    def read():
        calls.append(1)
        if len(calls) == 1:
            error = sqlite3.OperationalError('busy')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            error.execution_claim_read_closed = True
            raise error
        return 'receipt'
    assert wait.read_retry(read) == 'receipt'
    assert wait.used_ms == 10 and not wait.active
    def unknown():
        error = sqlite3.OperationalError('busy')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error
    with pytest.raises(sqlite3.OperationalError):
        wait.read_retry(unknown)
    assert wait.used_ms == 10


def ledger(tmp_path, name):
    path = tmp_path/name
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE investigation_runs(id TEXT,claim_token TEXT,status TEXT)')
        db.execute("INSERT INTO investigation_runs VALUES('run','claim','RUNNING')")
    CollectionRecoveryStore.install(path)
    return CollectionRecoveryStore(path, 'run', 'claim', local_health_check=lambda: None)


def test_wait_policy_opt_in_legacy_fingerprint_and_immutability(tmp_path):
    plan = BudgetPlan(2, ('A',), 1)
    legacy = ledger(tmp_path, 'legacy')
    legacy.freeze('freeze', plan)
    assert 'wait_policy' not in legacy.snapshot()
    assert legacy.receipt('freeze', legacy.fingerprint('freeze', asdict(plan)))
    local = ledger(tmp_path, 'local')
    local.freeze('freeze', plan, wait_policy='claim_local_v1')
    state = local.snapshot()
    assert state['wait_policy'] == 'claim_local_v1'
    assert state['plan'] == json.loads(json.dumps(asdict(plan)))
    with pytest.raises(RecoveryConflict):
        local.freeze('other', plan)
    with pytest.raises(RecoveryConflict):
        legacy.freeze('other', plan, wait_policy='claim_local_v1')
    with pytest.raises(RecoveryConflict):
        local.freeze('unsupported', plan, wait_policy='v99')
    local.prepare('attempt', account_id='A', auth_generation='g', route_id='r',
                  incident_id='i', phase='search', effect=Effect.READ, now_ms=1)
    state = local.snapshot()
    state['wait_used_ms'] = 1
    with sqlite3.connect(local.db_path) as db:
        db.execute('UPDATE collection_recovery_runs SET state=?', (json.dumps(state),))
    with pytest.raises(RecoveryConflict, match='contradictory'):
        local.snapshot()


def test_checkpoint_hidden_busy_uses_bound_controller(tmp_path):
    from backend.investigation_creation.worker import _LeaseHeartbeat
    clock = Clock()
    calls = []
    def receipt(run, claim, timeout):
        calls.append(timeout)
        if len(calls) < 3:
            error = sqlite3.OperationalError('busy')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            error.execution_claim_read_closed = True
            raise error
        return 'fresh'
    health = _LeaseHeartbeat(SimpleNamespace(heartbeat_receipt=receipt), 'run', 'claim',
                             interval_seconds=1)
    wait = bind_on_health(health, db_path=tmp_path/'db', run_id='run', claim_token='claim',
                         monotonic=clock, sleep=clock.sleep)
    health.checkpoint()
    assert calls == [0, 0, 0] and wait.used_ms == 20 and not wait.active


def test_worker_checkpoint_exhaustion_remains_explicit_recovery_stop(tmp_path):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    from backend.investigation_creation.worker import _LeaseHeartbeat
    clock = Clock()
    health = _LeaseHeartbeat(SimpleNamespace(heartbeat_receipt=lambda *a, **k: 'fresh'),
                             'run', 'claim', interval_seconds=1)
    wait = bind_on_health(health, db_path=tmp_path/'db', run_id='run', claim_token='claim',
                         limit_ms=10, monotonic=clock, sleep=clock.sleep)
    with pytest.raises(RecoveryWaitExhausted):
        wait.pause(.02)
    with pytest.raises(RecoveryDeferred) as caught:
        health.assert_owned()
    assert caught.value.reason == 'wait_budget_exhausted'
    assert not health._lost.is_set()
    # Interruption cleanup constructs a fresh lease; it can still obtain fresh
    # authority to preserve completed work and persist the explicit stop.
    cleanup = _LeaseHeartbeat(health.store, 'run', 'claim', interval_seconds=1)
    cleanup.assert_owned()


def test_new_claim_resets_only_local_wait_not_attempt_history(tmp_path):
    from backend.audit_agent.collection_recovery import Outcome
    store = ledger(tmp_path, 'run-db')
    plan = BudgetPlan(2, ('A',), 1)
    store.freeze('freeze', plan, wait_policy='claim_local_v1')
    first = store.prepare('attempt', account_id='A', auth_generation='g', route_id='r',
        incident_id='i', phase='search', effect=Effect.READ, now_ms=1)
    store.settle('settled', 'attempt', outcome=Outcome.COMMITTED, evidence_ref='receipt',
                 old_operation_ended=True, reconciled=True)
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='new'")
    resumed = CollectionRecoveryStore(store.db_path, 'run', 'new', local_health_check=lambda: None)
    health = SimpleNamespace(check=lambda: None, run_id='run', claim_token='new')
    wait = bind_on_health(health, db_path=store.db_path, run_id='run', claim_token='new')
    assert wait.used_ms == 0
    assert resumed.snapshot()['launches'] == 1
    assert resumed.snapshot()['attempts']['attempt']['creating_claim'] == 'claim'
    replay = resumed.prepare('attempt', account_id='A', auth_generation='g', route_id='r',
        incident_id='i', phase='search', effect=Effect.READ, now_ms=1)
    assert replay['replayed'] and not replay['launch_allowed']
    assert first['attempt']['creating_claim'] == 'claim'


def test_bootstrap_legacy_disables_cached_local_controller(tmp_path, monkeypatch):
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    from backend.audit_agent.collection_recovery_setup import bootstrap_wait_policy, select_wait_policy
    from backend.audit_agent.collection_recovery_reporting import read_recovery_summary
    from backend.investigation_creation.worker import _LeaseHeartbeat
    store = ledger(tmp_path, 'legacy-bootstrap')
    store.freeze('freeze', BudgetPlan(2, ('A',), 1))
    calls = []
    def receipt(*args, **kwargs):
        calls.append(kwargs['timeout'])
        if len(calls) == 1:
            error = sqlite3.OperationalError('busy')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            error.execution_claim_read_closed = True
            raise error
        return 'fresh'
    health = _LeaseHeartbeat(SimpleNamespace(db_path=store.db_path, heartbeat_receipt=receipt),
                             'run', 'claim', interval_seconds=1)
    runner = CollectionRecoveryRunner(None, store, health, tmp_path/'reads', None, health.check)
    bootstrap_wait_policy(runner)
    controller = runner.local_wait
    select_wait_policy(runner, store._snapshot())
    assert runner.local_wait is None and health.collection_wait_enabled is False
    assert health.collection_wait_controller is controller
    # Exhausted provisional budget must not become a second legacy limit.
    monkeypatch.setattr(controller, 'check', lambda: pytest.fail('legacy used provisional budget'))
    health.checkpoint()
    assert len(calls) == 2 and all(t > 0 for t in calls)
    original = store._snapshot
    reads = []
    def snapshot():
        reads.append(True)
        if len(reads) == 1:
            error = sqlite3.OperationalError('busy')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            error.recovery_snapshot_read_closed = True
            raise error
        return original()
    monkeypatch.setattr(store, '_snapshot', snapshot)
    result = read_recovery_summary(store, None, health=health, check=health.check)
    assert result['version'] == 1 and len(reads) == 2
    runner.activate_wait_policy('claim_local_v1')
    assert runner.local_wait is controller and health.collection_wait_enabled is True
