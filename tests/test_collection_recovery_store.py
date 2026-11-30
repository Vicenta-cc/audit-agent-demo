"""Durable recovery accounting with temporary SQLite and independent processes."""
from contextlib import contextmanager
import json
import selectors
import sqlite3
import subprocess
import sys
import time

import pytest

from backend.audit_agent.collection_recovery import BudgetPlan, Effect, FailureKind, Outcome
from backend.audit_agent.collection_recovery_store import (
    CollectionRecoveryStore, RecoveryBlocked, RecoveryCommitUnknown, RecoveryConflict,
)
from backend.investigation_creation.errors import LeaseLostError


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / 'run.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE investigation_runs(id TEXT PRIMARY KEY, claim_token TEXT,status TEXT)')
        db.execute("INSERT INTO investigation_runs VALUES('run','old','RUNNING')")
    CollectionRecoveryStore.install(path)
    store = CollectionRecoveryStore(path, 'run', 'old', local_health_check=lambda: None)
    store.freeze('freeze', BudgetPlan(2, ('A', 'B', 'C'), 1))
    return store


def prepare(store, token='attempt', account='A', generation='g1', effect=Effect.READ):
    return store.prepare(token, account_id=account, auth_generation=generation,
        route_id='route-' + account, incident_id='incident', phase='search', effect=effect, now_ms=100)


def settle(store, attempt='attempt', token='settle', **overrides):
    return store.settle(token, attempt, **dict(outcome=Outcome.COMMITTED, evidence_ref='receipt',
        old_operation_ended=True, reconciled=True, **overrides))


def replace_claim(store):
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='new'")
    return CollectionRecoveryStore(store.db_path, 'run', 'new', local_health_check=lambda: None)


@contextmanager
def independent_writer(path):
    code = """import sqlite3,sys
c=sqlite3.connect(sys.argv[1]);c.execute('BEGIN IMMEDIATE')
print('locked',flush=True);sys.stdin.readline();c.rollback();c.close()
"""
    child = subprocess.Popen([sys.executable, '-c', code, str(path)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            assert selector.select(5)
        assert child.stdout.readline().strip() == 'locked'
        yield
    finally:
        _, error = child.communicate('release\n', timeout=5)
        assert child.returncode == 0, error


def test_explicit_install_and_immutable_budget(tmp_path, ledger):
    unused = tmp_path / 'not-created.sqlite3'
    CollectionRecoveryStore(unused, 'run', 'claim', local_health_check=lambda: None)
    assert not unused.exists()
    assert ledger.freeze('freeze-again', BudgetPlan(2, ('A', 'B', 'C'), 1))['launch_limit'] == 12
    with pytest.raises(RecoveryConflict):
        ledger.freeze('different', BudgetPlan(3, ('A', 'B', 'C'), 1))
    with sqlite3.connect(ledger.db_path) as db:
        db.execute('UPDATE collection_recovery_runs SET protocol=99')
    with pytest.raises(RecoveryConflict):
        ledger.snapshot()
    with pytest.raises(RecoveryConflict):
        ledger.record_busy_scan('scan')


def test_prepare_replay_not_launch_authority_payload_conflict_and_pending_barrier(ledger):
    result = prepare(ledger)
    assert result['launch_allowed'] and not result['replayed']
    again = prepare(ledger)
    assert again['replayed'] and not again['launch_allowed']
    with pytest.raises(RecoveryConflict):
        prepare(ledger, account='B')
    with pytest.raises(RecoveryBlocked):
        prepare(ledger, 'new', 'B')
    assert ledger.snapshot()['launches'] == 1
    settle(ledger)
    assert prepare(ledger, 'new', 'B')['launch_allowed']


@pytest.mark.parametrize('effect', [Effect.READ, Effect.MUTATION])
def test_unknown_requires_original_ended_reconciliation_and_mutation_receipt(ledger, effect):
    prepare(ledger, effect=effect)
    ledger.mark_unknown('unknown', 'attempt')
    with pytest.raises(RecoveryBlocked):
        prepare(ledger, 'next', 'B')
    with pytest.raises(RecoveryBlocked):
        ledger.settle('bad', 'attempt', outcome=Outcome.UNKNOWN, evidence_ref='check',
            old_operation_ended=False, reconciled=True, abandon=True)
    if effect == Effect.MUTATION:
        with pytest.raises(RecoveryBlocked):
            ledger.settle('abandon', 'attempt', outcome=Outcome.UNKNOWN, evidence_ref='check',
                old_operation_ended=True, reconciled=True, abandon=True)
        ledger.settle('rollback', 'attempt', outcome=Outcome.ROLLED_BACK, evidence_ref='rollback-proof',
                      old_operation_ended=True, reconciled=True)
    else:
        ledger.settle('abandon', 'attempt', outcome=Outcome.UNKNOWN, evidence_ref='read-reconciliation',
                      old_operation_ended=True, reconciled=True, abandon=True)
    assert prepare(ledger, 'next', 'B')['launch_allowed']


def test_takeover_keeps_original_identity_and_aggregate_budget(ledger):
    old = prepare(ledger)['attempt']
    newer = replace_claim(ledger)
    with pytest.raises(LeaseLostError):
        ledger.record_busy_scan('stale')
    assert prepare(newer)['replayed']
    with pytest.raises(RecoveryBlocked):
        prepare(newer, 'new', 'B')
    settle(newer)
    prepare(newer, 'new', 'B', 'g2')
    saved = newer.snapshot()['attempts']
    for key in ['account_id', 'auth_generation', 'route_id', 'creating_claim', 'effect', 'phase']:
        assert saved['attempt'][key] == old[key]
    assert saved['new']['creating_claim'] == 'new'
    assert newer.snapshot()['launches'] == 2


def test_local_streak_progress_and_busy_are_independent(ledger):
    ledger.record_busy_scan('scan')
    ledger.record_busy_scan('scan')
    ledger.record_local_retry('local-A', incident_id='i', account_id='A')
    with pytest.raises(RecoveryBlocked):
        ledger.record_local_retry('exhausted-A', incident_id='i', account_id='A')
    ledger.record_local_retry('local-C', incident_id='i', account_id='C')
    ledger.progress('progress', progress_id='durable-page-1', incident_id='i', evidence_ref='page-receipt')
    ledger.record_local_retry('local-A2', incident_id='i', account_id='A')
    ledger.progress('progress-again', progress_id='durable-page-1', incident_id='i', evidence_ref='page-receipt')
    with pytest.raises(RecoveryBlocked):
        ledger.record_local_retry('not-replenished', incident_id='i', account_id='A')
    state = ledger.snapshot()
    assert state['busy_scans'] == 1 and state['local_retries'] == 3 and state['launches'] == 0


def test_auth_generation_and_cooldowns_survive_restart(ledger):
    ledger.auth_failure('auth', account_id='A', auth_generation='g1', cooldown_until_ms=200)
    ledger.auth_failure('auth', account_id='A', auth_generation='g1', cooldown_until_ms=200)
    newer = replace_claim(ledger)
    with pytest.raises(RecoveryBlocked):
        prepare(newer)
    with pytest.raises(RecoveryBlocked):
        prepare(newer, generation='g2')
    assert newer.prepare('healthy-generation', account_id='A', auth_generation='g2', route_id='route2',
        incident_id='i', phase='search', effect=Effect.READ, now_ms=201)['launch_allowed']
    assert newer.snapshot()['auth_failures'] == 1
    settle(newer, 'healthy-generation')
    with pytest.raises(RecoveryBlocked):
        newer.prepare('still-isolated', account_id='A', auth_generation='g1', route_id='route3',
            incident_id='i', phase='search', effect=Effect.READ, now_ms=99999)
    newer.cooldown('pool', until_ms=1000)
    with pytest.raises(RecoveryBlocked):
        prepare(newer, 'pool-blocked', 'C')


def test_shared_exit_fault_needs_distinct_accounts_and_trusted_probe(ledger):
    def failure(token, account):
        return ledger.shared_fault(token, account_id=account, exit_id='exit', phase='search',
                                   signature=FailureKind.NETWORK, code='connect_timeout', until_ms=500)
    assert not failure('a1', 'A')['shared']
    assert not failure('a2', 'A')['shared']
    result = failure('b', 'B')
    assert result['shared']
    newer = replace_claim(ledger)
    with pytest.raises(RecoveryBlocked):
        prepare(newer, 'blocked', 'C')
    with pytest.raises(RecoveryBlocked):
        newer.clear_shared('bad-probe', shared_key=result['shared_key'], probe_receipt='probe', recovered=False)
    newer.clear_shared('probe', shared_key=result['shared_key'], probe_receipt='confirmed-probe', recovered=True)
    assert prepare(newer, 'healthy', 'C')['launch_allowed']


def test_wait_accumulates_single_segment_across_restart_and_clock_rollback(ledger):
    ledger.wait('begin', event='begin', now_ms=1000, reason='pool')
    ledger.wait('same-segment', event='begin', now_ms=1500, reason='resource')
    assert ledger.snapshot()['wait_used_ms'] == 500
    newer = replace_claim(ledger)
    backwards = newer.wait('backwards', event='checkpoint', now_ms=100, reason='resource')
    assert backwards['waited_ms'] == 500 and backwards['deferred'] and backwards['clock_regressed']
    with pytest.raises(RecoveryBlocked):
        prepare(newer, 'clock-not-verified')
    newer.reconcile_wait_clock('clock-proof', elapsed_ms=500, now_ms=1500, evidence_ref='monotonic-proof')
    assert newer.wait('forward', event='end', now_ms=2000, reason='resource')['waited_ms'] == 1500
    newer.wait('newwait', event='begin', now_ms=5000, reason='reconciliation')
    result = newer.wait('exhausted', event='checkpoint', now_ms=4_000_000, reason='reconciliation')
    assert result['deferred'] and result['remaining_ms'] == 0
    assert newer.snapshot()['wait_used_ms'] == 3_600_000
    with sqlite3.connect(newer.db_path) as db:
        assert db.execute('SELECT status FROM investigation_runs').fetchone()[0] == 'RUNNING'


def test_launch_budget_cannot_replenish_on_progress_or_takeover(ledger):
    current = ledger
    for index in range(12):
        prepare(current, f'a{index}', ('A','B','C')[index % 3])
        settle(current, f'a{index}', f's{index}')
        current.progress(f'p{index}', progress_id=f'page{index}', incident_id='incident', evidence_ref=f'receipt{index}')
        if index == 5:
            current = replace_claim(current)
    with pytest.raises(RecoveryBlocked):
        prepare(current, 'over-limit')
    assert current.snapshot()['launches'] == 12


def test_independent_begin_busy_safe_same_token_retry_without_counter_spend(ledger):
    with independent_writer(ledger.db_path):
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            ledger.record_busy_scan('scan')
        assert time.monotonic() - started < .5
    ledger.record_busy_scan('scan')
    assert ledger.snapshot()['busy_scans'] == 1


@pytest.mark.parametrize('committed', [False, True])
def test_unknown_commit_exposes_exact_receipt_identity_without_replay(ledger, monkeypatch, committed):
    calls = []
    def uncertain(db):
        calls.append(True)
        if committed:
            db.commit()
        raise sqlite3.OperationalError('injected missing acknowledgement')
    monkeypatch.setattr(ledger, '_commit', uncertain)
    with pytest.raises(RecoveryCommitUnknown) as error:
        ledger.record_busy_scan('original')
    assert calls == [True]
    result = ledger.receipt(error.value.operation_token, error.value.payload_hash)
    assert (result is not None) == committed
    if result:
        assert result['busy_scans'] == 1 and result['replayed'] and not result['launch_allowed']
    with pytest.raises(RecoveryConflict) if committed else __import__('contextlib').nullcontext():
        ledger.receipt('original', 'different-hash')


def test_independent_process_crash_after_commit_receipt_survives(ledger):
    code = """import os,sys
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
s=CollectionRecoveryStore(sys.argv[1],'run','old',local_health_check=lambda:None)
def commit(db):
 db.commit();os._exit(0)
s._commit=commit
s.record_busy_scan('crashed')
"""
    child = subprocess.run([sys.executable, '-c', code, str(ledger.db_path)], capture_output=True, text=True, timeout=10)
    assert child.returncode == 0, child.stderr
    result = ledger.receipt('crashed', ledger.fingerprint('busy_scan', {}))
    assert result['busy_scans'] == 1 and result['replayed']
    assert ledger.record_busy_scan('crashed')['replayed']
    assert ledger.snapshot()['busy_scans'] == 1


def test_independent_claim_replacement_fences_mutation(ledger):
    code = "import sqlite3,sys\nwith sqlite3.connect(sys.argv[1]) as d:d.execute(\"UPDATE investigation_runs SET claim_token='new'\")"
    child = subprocess.run([sys.executable, '-c', code, str(ledger.db_path)], capture_output=True, text=True, timeout=10)
    assert child.returncode == 0, child.stderr
    with pytest.raises(LeaseLostError):
        ledger.record_busy_scan('old')
    assert ledger.snapshot()['busy_scans'] == 0


def test_health_and_running_state_are_required(ledger):
    with sqlite3.connect(ledger.db_path) as db:
        db.execute("UPDATE investigation_runs SET status='REPORT_GENERATING'")
    with pytest.raises(LeaseLostError):
        ledger.record_busy_scan('not-running')
    with pytest.raises(ValueError):
        CollectionRecoveryStore(ledger.db_path, 'run', '', local_health_check=lambda: None)


def test_health_lost_during_receipt_insert_prevents_actual_commit(ledger, monkeypatch):
    connect = sqlite3.connect
    stopped = False
    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        def trace(sql):
            nonlocal stopped
            if sql.startswith('INSERT INTO collection_recovery_receipts'):
                stopped = True
        db.set_trace_callback(trace)
        return db
    def check():
        if stopped:
            raise LeaseLostError('execution stopped during receipt preparation')
    monkeypatch.setattr(sqlite3, 'connect', traced)
    ledger.local_health_check = check
    with pytest.raises(LeaseLostError):
        ledger.record_busy_scan('stopped-at-insert')
    assert ledger.snapshot()['busy_scans'] == 0
    assert ledger.receipt('stopped-at-insert', ledger.fingerprint('busy_scan', {})) is None


def test_two_processes_cannot_launch_past_one_pending_attempt(ledger):
    code = """import sqlite3,sys,time
from backend.audit_agent.collection_recovery import Effect
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore,RecoveryBlocked
s=CollectionRecoveryStore(sys.argv[1],'run','old',local_health_check=lambda:None)
print('ready',flush=True);sys.stdin.readline()
for retry in range(100):
 try:
  s.prepare(sys.argv[2],account_id=sys.argv[2],auth_generation='g1',route_id='route',incident_id='i',phase='search',effect=Effect.READ,now_ms=100)
  print('prepared',flush=True);break
 except RecoveryBlocked:
  print('blocked',flush=True);break
 except sqlite3.OperationalError as e:
  if e.sqlite_errorcode != sqlite3.SQLITE_BUSY:raise
  time.sleep(.01)
else:raise AssertionError('external BEGIN retries exhausted')
"""
    children = [subprocess.Popen([sys.executable, '-c', code, str(ledger.db_path), account],
                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for account in ('A', 'B')]
    try:
        for child in children:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(5)
            assert child.stdout.readline().strip() == 'ready'
        for child in children:
            child.stdin.write('start\n')
            child.stdin.flush()
        results = []
        for child in children:
            output, error = child.communicate(timeout=10)
            assert child.returncode == 0, error
            results.append(output.strip())
        assert sorted(results) == ['blocked', 'prepared']
        assert ledger.snapshot()['launches'] == 1
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


def test_claim_cannot_be_replaced_between_fence_and_receipt_commit(ledger, monkeypatch):
    original = ledger._commit
    def commit(db):
        code = """import sqlite3,sys
try:
 with sqlite3.connect(sys.argv[1],timeout=0) as c:c.execute("UPDATE investigation_runs SET claim_token='new'")
except sqlite3.OperationalError as e:
 assert e.sqlite_errorcode==sqlite3.SQLITE_BUSY
else:raise AssertionError('claim replacement crossed live accounting transaction')
"""
        child = subprocess.run([sys.executable, '-c', code, str(ledger.db_path)], capture_output=True, text=True, timeout=10)
        assert child.returncode == 0, child.stderr
        original(db)
    monkeypatch.setattr(ledger, '_commit', commit)
    assert prepare(ledger)['launch_allowed']
    assert ledger.snapshot()['attempts']['attempt']['creating_claim'] == 'old'


def test_structured_shared_code_and_progress_identity_cannot_be_conflated(ledger):
    for account, code in [('A', 'connect_timeout'), ('B', 'tls_failure')]:
        result = ledger.shared_fault('fault-' + account, account_id=account, exit_id='exit', phase='search',
            signature=FailureKind.NETWORK, code=code, until_ms=500)
        assert not result['shared']
    ledger.progress('p', progress_id='page1', incident_id='i', evidence_ref='receipt1')
    with pytest.raises(RecoveryConflict):
        ledger.progress('p2', progress_id='page1', incident_id='other', evidence_ref='receipt1')


def test_expired_shared_marker_still_requires_probe(ledger):
    for account in ('A', 'B'):
        ledger.shared_fault('fault-' + account, account_id=account, exit_id='exit', phase='search',
            signature=FailureKind.NETWORK, code='connect_timeout', until_ms=50)
    with pytest.raises(RecoveryBlocked):
        prepare(ledger, 'blocked', 'C')


def test_active_wait_must_end_before_launch_and_short_end_is_not_failure(ledger):
    ledger.wait('start', event='begin', now_ms=10, reason='busy_pool')
    with pytest.raises(RecoveryBlocked):
        prepare(ledger)
    result = ledger.wait('stop', event='end', now_ms=20, reason='busy_pool')
    assert not result['deferred'] and result['waited_ms'] == 10
    assert prepare(ledger)['launch_allowed']


def test_clock_regression_defers_even_after_wall_clock_catches_up(ledger):
    ledger.wait('start', event='begin', now_ms=1000, reason='pool')
    ledger.wait('back', event='checkpoint', now_ms=100, reason='pool')
    assert ledger.wait('caught-up', event='end', now_ms=1100, reason='pool')['deferred']
    with pytest.raises(RecoveryBlocked):
        prepare(ledger)
    with pytest.raises(RecoveryConflict):
        ledger.reconcile_wait_clock('bad-clock', elapsed_ms=10, now_ms=1, evidence_ref='bad-proof')
    ledger.reconcile_wait_clock('verified', elapsed_ms=900, now_ms=1100, evidence_ref='elapsed-proof')
    assert ledger.snapshot()['wait_used_ms'] == 1000
    assert prepare(ledger)['launch_allowed']


def test_independent_auth_failures_do_not_infer_shared_exit_failure(ledger):
    for account in ('A', 'B'):
        ledger.auth_failure('auth-' + account, account_id=account, auth_generation='g1', cooldown_until_ms=1000)
        with pytest.raises(ValueError):
            ledger.shared_fault('false-shared-' + account, account_id=account, exit_id='exit', phase='search',
                                signature=FailureKind.AUTH_INVALID, code='invalid_cookie', until_ms=1000)
    assert prepare(ledger, 'healthy-C', 'C')['launch_allowed']


@pytest.mark.parametrize('kind', [FailureKind.SHARED_EXIT, FailureKind.RATE_LIMIT])
def test_confirmed_shared_fault_blocks_other_accounts_immediately(ledger, kind):
    result = ledger.shared_fault('shared', account_id='A', exit_id='exit', phase='search',
                                signature=kind, code='confirmed_shared', until_ms=1000)
    assert result['shared']
    with pytest.raises(RecoveryBlocked):
        prepare(ledger, 'cannot-bypass', 'C')


@pytest.mark.parametrize('cleanup', ['close', 'rollback'])
def test_cleanup_failure_retains_original_receipt_identity(ledger, monkeypatch, cleanup):
    connect = sqlite3.connect
    class Connection:
        def __init__(self, *args, **kwargs):
            self.db = connect(*args, **kwargs)
        def __getattr__(self, name):
            return getattr(self.db, name)
        def rollback(self):
            self.db.rollback()
            if cleanup == 'rollback':
                raise sqlite3.OperationalError('rollback acknowledgement lost')
        def close(self):
            self.db.close()
            if cleanup == 'close':
                raise sqlite3.OperationalError('close acknowledgement lost')
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', Connection)
        if cleanup == 'rollback':
            def unknown(db):
                raise sqlite3.OperationalError('commit result unknown')
            patch.setattr(ledger, '_commit', unknown)
        with pytest.raises(RecoveryCommitUnknown) as error:
            ledger.record_busy_scan('cleanup-uncertain')
    assert error.value.operation_token == 'cleanup-uncertain'
    result = ledger.receipt(error.value.operation_token, error.value.payload_hash)
    assert (result is not None) == (cleanup == 'close')
