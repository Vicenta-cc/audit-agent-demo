"""Typed producer results and original-owner cleanup, entirely offline."""
from dataclasses import replace
import sqlite3
import time
import pytest
from backend.audit_agent.account_operation_guard import protected_account_operation
from backend.audit_agent.account_operation_store import AccountOperationConflict, AccountOperationPending
from backend.audit_agent.collection_recovery import FailureEvidence, FailureKind, FaultScope, Outcome
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.task_admission import resources


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(resources.settings, 'crawler_browser_profile_root', tmp_path/'profiles')
    monkeypatch.setattr(resources.settings, 'crawler_camoufox_state_root', tmp_path/'browsers')
    monkeypatch.setattr(resources.settings, 'request_scheduler_db', tmp_path/'routes.db')
    store = CrawlerAccountStore(tmp_path/'accounts.db')
    account = store.create(platform='dy', display_name='offline')
    store.save_douyin_auth_state(account['id'], 'cipher', 'identity')
    return store, store.get(account['id'])


def auth(handle, **changes):
    evidence = FailureEvidence(FailureKind.AUTH_INVALID, scope=FaultScope.ACCOUNT,
        outcome=Outcome.ROLLED_BACK, source='platform_adapter', code='ACCOUNT_AUTH_INVALID',
        account_id=handle.intent['account_id'], operation_token=handle.token)
    handle.confirm_auth_invalid(replace(evidence, **changes),
        expected_auth_revision=handle.intent['expected_auth_revision'],
        profile_generation=handle.intent['profile_generation'])


def operation(store, account, **kwargs):
    return protected_account_operation(store, account['id'], token='op', job_id='job', owner_id='owner', **kwargs)


@pytest.mark.parametrize('result,state,status', [('success','completed','active'),('other','non_auth_error','active'),('auth','auth_failed','expired')])
def test_explicit_results(setup, result, state, status):
    store, account = setup
    with resources.account_lease('dy', account['id'], account_store=store):
        with operation(store, account) as handle:
            if result == 'auth': auth(handle)
            elif result == 'success': handle.confirm_success()
            else: handle.confirm_non_auth_failure()
    assert store.get_account_operation('op')['state'] == state
    assert store.get(account['id'])['status'] == status


@pytest.mark.parametrize('changes', [dict(source='exception'),dict(code='POOL_EMPTY'),dict(account_id='wrong'),dict(operation_token='wrong'),dict(outcome=Outcome.UNKNOWN),dict(scope=FaultScope.UNKNOWN)])
def test_untrusted_auth_does_not_expire(setup, changes):
    store, account = setup
    with resources.account_lease('dy', account['id'], account_store=store):
        with operation(store, account) as handle:
            with pytest.raises(AccountOperationConflict): auth(handle, **changes)
            handle.confirm_non_auth_failure()
    assert store.get(account['id'])['status'] == 'active'


def test_unknown_body_preserves_pending_and_fd_until_explicit_reconciliation(setup):
    store, account = setup
    with resources.account_lease('dy', account['id'], account_store=store):
        with pytest.raises(AccountOperationPending):
            with operation(store, account) as handle:
                raise ValueError('unknown, not a non-auth result')
    assert store.get_account_operation('op')['state'] == 'pending'
    assert resources.acquire_account_handle('dy', account['id'], account_store=store, auth_recovery=True) is None
    handle.confirm_non_auth_failure()  # Original owner reconciles without rerunning collection.
    deadline = time.monotonic() + 5
    while store.get_account_operation('op')['state'] == 'pending':
        assert time.monotonic() < deadline
        time.sleep(.02)
    assert store.get(account['id'])['status'] == 'active'


def test_auth_waits_for_browser_and_database_under_original_fd(setup):
    store, account = setup
    stopped = [False]
    with resources.account_lease('dy', account['id'], account_store=store):
        with pytest.raises(AccountOperationPending):
            with operation(store, account, stopped_check=lambda: stopped[0]) as handle:
                auth(handle)
    assert store.get_account_operation('op')['state'] == 'pending'
    writer = sqlite3.connect(store.db_path)
    writer.execute('BEGIN IMMEDIATE')
    stopped[0] = True
    time.sleep(.15)
    assert store.get_account_operation('op')['state'] == 'pending'
    assert resources.acquire_account_handle('dy', account['id'], account_store=store, auth_recovery=True) is None
    writer.rollback(); writer.close()
    deadline = time.monotonic() + 5
    while store.get_account_operation('op')['state'] == 'pending':
        assert time.monotonic() < deadline
        time.sleep(.02)
    assert store.get(account['id'])['status'] == 'expired'


def test_reentry_never_repeats_old_body(setup):
    store, account = setup
    with resources.account_lease('dy', account['id'], account_store=store):
        with operation(store, account) as handle: handle.confirm_success()
        with pytest.raises(AccountOperationPending):
            with operation(store, account): pytest.fail('replayed body')


@pytest.mark.parametrize('phase', ['begin', 'settle'])
def test_lost_commit_reply_reconciles_without_replaying_body(setup, monkeypatch, phase):
    store, account = setup
    method = 'begin_account_operation' if phase == 'begin' else 'settle_account_operation'
    original = getattr(store, method)
    calls = []
    def lost(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result['operation_token'])
        raise OSError('reply lost after committed transaction')
    monkeypatch.setattr(store, method, lost)
    body = []
    with resources.account_lease('dy', account['id'], account_store=store):
        with pytest.raises((AccountOperationPending, OSError)):
            with operation(store, account) as handle:
                body.append(True)
                auth(handle)
    monkeypatch.setattr(store, method, original)
    deadline = time.monotonic() + 5
    while True:
        fd = resources.acquire_account_handle('dy', account['id'], account_store=store, auth_recovery=True)
        if fd is not None:
            fd.close(); break
        assert time.monotonic() < deadline
        time.sleep(.02)
    assert calls == ['op']
    assert body == ([] if phase == 'begin' else [True])
    assert store.get_account_operation('op')['state'] == ('non_auth_error' if phase == 'begin' else 'auth_failed')


def test_registered_borrower_must_end_before_operation_settles(setup):
    from backend.audit_agent.account_operation_guard import register_account_operation_bundle
    store, account = setup
    with resources.account_lease('dy', account['id'], account_store=store):
        with pytest.raises(AccountOperationPending):
            with operation(store, account) as handle:
                route = resources.ExecutionLeaseBundle('job','owner',account['id'])
                route.account_store = store
                assert route.acquire()
                register_account_operation_bundle(route)
                borrowing = route.borrow()
                borrowing.__enter__()
                handle.confirm_success()
                assert route.close() is False
    assert store.get_account_operation('op')['state'] == 'pending'
    borrowing.__exit__(None,None,None)
    deadline=time.monotonic()+5
    while store.get_account_operation('op')['state']=='pending':
        assert time.monotonic()<deadline
        time.sleep(.02)


def test_generation_mismatch_cannot_be_confirmed(setup):
    store, account=setup
    with resources.account_lease('dy',account['id'],account_store=store):
        with operation(store,account) as handle:
            evidence=FailureEvidence(FailureKind.AUTH_INVALID,scope=FaultScope.ACCOUNT,
                outcome=Outcome.ROLLED_BACK,source='platform_adapter',code='ACCOUNT_AUTH_INVALID',
                account_id=account['id'],operation_token='op')
            with pytest.raises(AccountOperationConflict):
                handle.confirm_auth_invalid(evidence,expected_auth_revision=999,profile_generation='stale')
            handle.confirm_non_auth_failure()


def test_returned_external_borrow_still_requires_original_route_drain(setup):
    store, account=setup
    with resources.account_lease('dy',account['id'],account_store=store):
        route=resources.ExecutionLeaseBundle('job','owner',account['id'])
        route.account_store=store
        assert route.acquire()
        with pytest.raises(AccountOperationPending):
            with operation(store,account) as handle:
                with route.borrow(): pass
                handle.confirm_success()
        assert store.get_account_operation('op')['state']=='pending'
        assert route.close() is True
    deadline=time.monotonic()+5
    while store.get_account_operation('op')['state']=='pending':
        assert time.monotonic()<deadline
        time.sleep(.02)


def test_parallel_same_token_has_one_body_and_loser_cannot_settle_winner(setup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Barrier, Event, Lock
    store, account = setup
    gate, loser_done, serial = Barrier(2), Event(), Lock()
    reads, bodies, failures = [0], [], []
    original = store.get_account_operation
    def aligned(token, **kwargs):
        result = original(token, **kwargs)
        with serial:
            first = reads[0] < 2
            reads[0] += 1
        if first:
            assert result is None
            gate.wait(timeout=5)
        return result
    monkeypatch.setattr(store, 'get_account_operation', aligned)
    def work():
        try:
            with operation(store, account) as handle:
                bodies.append(handle.intent['begin_nonce'])
                assert loser_done.wait(5)
                assert original('op')['state'] == 'pending'
                handle.confirm_success()
        except AccountOperationConflict as error:
            failures.append(error)
            loser_done.set()
    with resources.account_lease('dy', account['id'], account_store=store):
        contexts = [copy_context(), copy_context()]
        with ThreadPoolExecutor(2) as workers:
            futures = [workers.submit(ctx.run, work) for ctx in contexts]
            for future in futures: future.result(timeout=10)
    assert len(bodies) == len(failures) == 1
    result = original('op')
    assert result['state'] == 'completed'
    assert result['begin_nonce'] == bodies[0]
