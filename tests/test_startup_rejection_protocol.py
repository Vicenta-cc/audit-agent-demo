"""Narrow startup refusal proof tests; full process/Worker tests live separately."""
from dataclasses import replace
import copy
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from backend.audit_agent import crawler_route as routes
from backend.audit_agent.crawler_read_operation import bind_read_operation
from backend.audit_agent.collection_recovery import (
    FailureKind, FaultScope, Effect, Outcome, FailureEvidence, RecoveryContext,
    BudgetPlan, Action, decide_recovery,
)
from test_managed_route_integration import managed, store_operation


def ack_request(snap):
    return dict(type='route_ack', **{key: getattr(snap, key) for key in (
        'operation_id', 'owner_id', 'lease_version', 'snapshot_digest', 'context_id')})


def expire(store):
    with sqlite3.connect(store.db_path) as db:
        db.execute('UPDATE route_operations SET expires_at=0')


def ack(store, snap, **kwargs):
    return store.ack(snap.operation_id, owner_id=snap.owner_id,
        lease_version=snap.lease_version, snapshot_digest=snap.snapshot_digest,
        context_id=snap.context_id, **kwargs)


def test_only_unacknowledged_exact_route_can_refuse_initial_ack(tmp_path):
    snap = managed(tmp_path)
    store = routes.RouteOperationStore(tmp_path / 'route.db')
    store_operation(store, snap)
    expire(store)
    with pytest.raises(routes.RouteStartupRejected) as caught:
        ack(store, snap, startup=True)
    assert caught.value.stage == 'route_ack'
    for bad in [replace(snap, owner_id='other'), replace(snap, lease_version=2),
                replace(snap, snapshot_digest='other'), replace(snap, context_id='other')]:
        with pytest.raises(ValueError) as error:
            ack(store, bad, startup=True)
        assert not isinstance(error.value, routes.RouteStartupRejected)
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE route_operations SET state='acked', ack_json='{}'")
    with pytest.raises(ValueError) as error:
        ack(store, snap, startup=True)
    assert not isinstance(error.value, routes.RouteStartupRejected)


def test_initial_ticket_refusal_requires_exact_acked_route(tmp_path):
    snap = managed(tmp_path)
    store = routes.RouteOperationStore(tmp_path / 'route.db')
    store_operation(store, snap)
    ack(store, snap)
    expire(store)
    args = dict(owner_id=snap.owner_id, snapshot_digest=snap.snapshot_digest, context_id=snap.context_id)
    with pytest.raises(routes.RouteStartupRejected) as caught:
        store.ticket(snap.operation_id, **args, startup_snapshot=snap)
    assert caught.value.stage == 'authority_initialize'
    for bad in [replace(snap, account_id='other'), replace(snap, lease_id='other'),
                replace(snap, lease_version=2)]:
        with pytest.raises(ValueError) as error:
            store.ticket(snap.operation_id, **args, startup_snapshot=bad)
        assert not isinstance(error.value, routes.RouteStartupRejected)
    with pytest.raises(ValueError) as error:
        store.ticket(snap.operation_id, **args)
    assert not isinstance(error.value, routes.RouteStartupRejected)


@pytest.mark.parametrize('tamper', ['none', 'attempt', 'claim', 'route', 'nonce', 'absent', 'unregistered', 'cleanup'])
def test_child_terminal_requires_matching_parent_proof_and_drain(tmp_path, tamper):
    snap = managed(tmp_path)
    health = SimpleNamespace(run_id='run', claim_token='claim', checkpoint_once=lambda **kwargs: None)
    with bind_read_operation(operation_token='token', account_id=snap.account_id,
            phase='search', attempt_id='attempt', payload_hash='hash') as operation:
        proof = operation.register_startup_rejection(stage='route_ack', snapshot=snap,
            health=health, pid=os.getpid(), request=ack_request(snap))
        proof = copy.deepcopy(proof)
        if tamper == 'attempt': proof['identity']['attempt_id'] = 'other'
        if tamper == 'claim': proof['execution']['claim_token'] = 'other'
        if tamper == 'route': proof['route']['operation_id'] = 'other'
        if tamper == 'nonce': proof['nonce'] = 'f' * 32
        if tamper == 'unregistered': operation._startup_rejection = None
        record = dict(version=1, identity=operation.identity.__dict__, status='failed',
            kind='startup_rejected', scope='unknown', code='ROUTE_START_EXPIRED',
            cleanup_complete=tamper != 'cleanup', producer_phase='browser_start',
            internal_startup_retries=0, effect='read', startup_rejection=proof)
        if tamper == 'absent': record.pop('startup_rejection')
        os.pwrite(operation.pass_fds[0], json.dumps(record).encode(), 0)
        operation.capture_after_drain()
        assert operation.receipt is None
        operation._adapter_returned = True
        operation.confirm_safe_end()
        if tamper == 'none':
            assert operation.failure_evidence.outcome == Outcome.COMMITTED
            assert operation.failure_evidence.kind == FailureKind.STARTUP_REJECTED
        else:
            assert operation.failure_evidence.outcome == Outcome.UNKNOWN
            assert operation.receipt is None


def test_startup_retry_is_bounded_and_never_switches_account():
    context = RecoveryContext(BudgetPlan(4, ('A', 'B', 'C'), 2), execution_valid=True,
        account_authorized=True, exit_valid=True, old_operation_ended=True,
        result_reconciled=True, auth_settled=True, safety_checks_clear=True,
        request_headroom=True, other_eligible_available=True, account_switch_allowed=True)
    failure = FailureEvidence(FailureKind.STARTUP_REJECTED, FaultScope.UNKNOWN,
        outcome=Outcome.COMMITTED, effect=Effect.READ, code='ROUTE_START_EXPIRED',
        phase='browser_start', receipt_ref='token')
    assert decide_recovery(failure, context).action == Action.RETRY_CURRENT
    exhausted = replace(context, local_retries=context.plan.short_retry_limit)
    assert decide_recovery(failure, exhausted).action == Action.WAIT_AND_RESUME
    assert decide_recovery(failure, replace(exhausted, waited_ms=context.plan.wait_limit_ms)).action == Action.STOP_OR_DEFER
    assert decide_recovery(replace(failure, outcome=Outcome.UNKNOWN, effect=Effect.MUTATION), context).action == Action.WAIT_AND_RESUME
    assert decide_recovery(failure, replace(context, old_operation_ended=False)).action == Action.WAIT_AND_RESUME


from test_collection_recovery_store import ledger


@pytest.mark.parametrize('mode', ['accepted', 'no_parent', 'wrong_claim', 'wrong_route'])
def test_ledger_requires_original_parent_acceptance_and_exact_bindings(ledger, tmp_path, mode):
    import hashlib
    from backend.audit_agent.collection_recovery_store import RecoveryConflict
    from backend.audit_agent.collection_recovery_reconcile import _artifact
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    snap = replace(managed(tmp_path), account_id='A')
    binding = ledger.bind_work('bind', work_id='work', descriptor={})
    ledger.prepare('attempt', account_id='A', auth_generation='g', route_id=snap.operation_id,
        incident_id='work', phase='search', effect=Effect.READ, now_ms=100,
        work_id='work', payload_hash=binding['payload_hash'], account_operation_token='token')
    directory = tmp_path / 'attempt'
    directory.mkdir()
    path = directory / 'result.json'
    path.write_text(json.dumps(dict(work_id='work', payload_hash=binding['payload_hash'],
        account_id='A', attempt_id='attempt', route_id=snap.operation_id,
        exit_id='192.0.2.1', exit_generation=1, delivery_pending=False, output=None)))
    health = SimpleNamespace(run_id='run', claim_token='wrong' if mode == 'wrong_claim' else 'old',
        checkpoint_once=lambda **kwargs: None)
    with bind_read_operation(operation_token='token', account_id='A', phase='search',
            attempt_id='attempt', payload_hash=binding['payload_hash']) as operation:
        proof = operation.register_startup_rejection(stage='route_ack',
            snapshot=replace(snap, operation_id='other') if mode == 'wrong_route' else snap,
            health=health, pid=os.getpid(), request=ack_request(replace(snap, operation_id='other') if mode == 'wrong_route' else snap))
        record = dict(version=1, identity=operation.identity.__dict__, status='failed',
            kind='startup_rejected', scope='unknown', code='ROUTE_START_EXPIRED',
            cleanup_complete=True, producer_phase='browser_start', internal_startup_retries=0,
            effect='read', startup_rejection=proof)
        os.pwrite(operation.pass_fds[0], json.dumps(record).encode(), 0)
        operation.capture_after_drain()
        operation._adapter_returned = True
        operation.confirm_safe_end()
        if mode == 'no_parent': operation._startup_rejection = None
        args = dict(receipt=record, output_ref=str(path), output_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        if mode == 'accepted':
            ledger.record_read_result('result', 'attempt', **args)
        else:
            with pytest.raises(RecoveryConflict):
                ledger.record_read_result('result', 'attempt', **args)
    terminal = directory / 'terminal.json'
    terminal.write_text(json.dumps(record))
    terminal.chmod(0o600)
    runner = SimpleNamespace(root=tmp_path, recovery=ledger)
    attempt = ledger.snapshot()['attempts']['attempt']
    if mode == 'accepted':
        assert _artifact(runner, 'attempt', attempt)['receipt'] == record
    else:
        with pytest.raises(RecoveryDeferred):
            _artifact(runner, 'attempt', attempt)


def test_initialize_after_prior_ticket_acceptance_never_acquires_rejection_proof(tmp_path, monkeypatch):
    from backend.audit_agent.crawler_request_authority import RequestAuthority
    snap = managed(tmp_path)
    store = routes.RouteOperationStore(tmp_path / 'route.db')
    store_operation(store, snap)
    ack(store, snap)
    health = SimpleNamespace(run_id='run', claim_token='claim', checkpoint_once=lambda **kwargs: None)
    with bind_read_operation(operation_token='token', account_id=snap.account_id,
            phase='search', attempt_id='attempt', payload_hash='hash') as operation:
        authority = RequestAuthority.__new__(RequestAuthority)
        authority.snapshot, authority.session, authority.options = snap, None, {}
        authority.read_operation, authority.execution_health = operation, health
        authority.pid, authority.identity = os.getpid(), {}
        authority._initial_ticket_approved = False
        authority.initial_ack = lambda: store.ticket(snap.operation_id, owner_id=snap.owner_id,
            snapshot_digest=snap.snapshot_digest, context_id=snap.context_id, startup_snapshot=snap)
        def session_failure(*args, **kwargs):
            raise RuntimeError('session initialization unknown')
        monkeypatch.setattr('tools.bound_proxy.BoundProxySession', session_failure)
        request = dict(request_id='r', channel='c', pid=os.getpid(), start_identity='s', digest='d')
        with pytest.raises(RuntimeError, match='session initialization unknown'):
            authority._execute('initialize', {}, request)
        expire(store)
        with pytest.raises(routes.RouteStartupRejected) as caught:
            authority._execute('initialize', {}, request)
        assert not hasattr(caught.value, 'startup_rejection')
        assert operation._startup_rejection is None


def test_receipt_pipe_cannot_turn_other_route_refusal_into_this_attempt(tmp_path):
    import subprocess
    import sys
    import threading
    snap = managed(tmp_path)
    other = replace(snap, operation_id='other-operation', context_id='other-context',
        account_id='other-account', profile_key=routes.route_contract().derive_profile_key('other-account'),
        lease_id='other-lease')
    store = routes.RouteOperationStore(tmp_path / 'route.db')
    store_operation(store, snap)
    store_operation(store, other)
    with sqlite3.connect(store.db_path) as db:
        db.execute('UPDATE route_operations SET expires_at=0 WHERE operation_id=?', (other.operation_id,))
    bundle = SimpleNamespace(snapshot=snap, route_operation_store=store, _lock=threading.RLock(),
        execution_health=SimpleNamespace(run_id='run', claim_token='claim', checkpoint_once=lambda **kwargs: None))
    with bind_read_operation(operation_token='token', account_id=snap.account_id,
            phase='search', attempt_id='attempt', payload_hash='hash') as operation:
        pipe = routes.RouteReceiptPipe(bundle)
        request = dict(type='route_ack', operation_id=other.operation_id, owner_id=other.owner_id,
            lease_version=other.lease_version, snapshot_digest=other.snapshot_digest, context_id=other.context_id)
        script = '''import os,select,sys
os.write(int(os.environ['MEDIACRAWLER_PROXY_RECEIPT_FD']),sys.argv[1].encode()+b'\\n')
fd=int(os.environ['MEDIACRAWLER_ROUTE_ACK_FD'])
print('reply' if select.select([fd],[],[],.3)[0] else 'no_reply')
'''
        child = subprocess.Popen([sys.executable, '-c', script, json.dumps(request)],
            env={**os.environ, **pipe.env}, pass_fds=pipe.pass_fds, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            pipe.start(child)
            stdout, stderr = child.communicate(timeout=5)
            assert child.returncode == 0, stderr
            assert stdout.strip() == 'no_reply'
            assert operation._startup_rejection is None
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            pipe.close()
