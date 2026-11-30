import sqlite3

import pytest

from backend.audit_agent.account_operation_guard import account_operation_identity
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.task_admission import resources


@pytest.fixture
def account(tmp_path, monkeypatch):
    from backend.audit_agent import crawler_route
    monkeypatch.setattr(resources.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(crawler_route, 'assert_fresh_account_stopped', lambda *args, **kwargs: None)
    store = CrawlerAccountStore(tmp_path / 'nondefault.sqlite3')
    value = store.create(platform='dy', display_name='offline')
    store.save_auth_state(value['id'], 'fixture-ciphertext', 'offline-identity')
    return store, value['id']


def begin(store, account_id, token='operation'):
    return store.begin_account_operation(account_id, token, job_id='job', owner_id='owner')


def test_pending_blocks_all_new_resource_claims_and_resource_only_recovery(account):
    store, account_id = account
    begin(store, account_id)
    with resources.account_lease('dy', account_id, account_store=store) as acquired:
        assert not acquired
    for recover in (False, True):
        assert resources.acquire_account_handle('dy', account_id, account_store=store,
                                                 recover_stopped=recover) is None
    bundle = resources.ExecutionLeaseBundle('job', 'owner', account_id)
    bundle.account_store = store
    assert not bundle.acquire()
    assert store.pending_account_operations(account_id)


def test_reentrant_main_lock_requires_same_operation_token_and_database(account, tmp_path):
    store, account_id = account
    with resources.account_lease('dy', account_id, account_store=store) as acquired:
        assert acquired
        intent = begin(store, account_id)
        with resources.account_lease('dy', account_id, account_store=store) as unproven:
            assert not unproven
        with account_operation_identity(store, intent):
            with resources.account_lease('dy', account_id, account_store=store) as proven:
                assert proven
            bundle = resources.ExecutionLeaseBundle('job', 'owner', account_id)
            bundle.account_store = store
            assert bundle.acquire()
            bundle.close()
        other = CrawlerAccountStore(tmp_path / 'other.sqlite3')
        with account_operation_identity(other, intent):
            with resources.account_lease('dy', account_id, account_store=store) as wrong_db:
                assert not wrong_db
        store.settle_account_operation(intent['operation_token'], outcome='completed')
    handle = resources.acquire_account_handle('dy', account_id, account_store=store)
    assert handle is not None
    handle.close()


def test_explicit_auth_recovery_retains_pending_until_verified_commit(account):
    store, account_id = account
    begin(store, account_id)
    handle = resources.acquire_account_handle('dy', account_id, account_store=store,
                                               recover_stopped=True, auth_recovery=True)
    assert handle is not None
    bundle = resources.ExecutionLeaseBundle('login', 'owner', account_id)
    bundle.account_store = store
    try:
        assert bundle.acquire(account_handle=handle)
    finally:
        bundle.close()
        handle.close()
    assert store.pending_account_operations(account_id)
    assert resources.acquire_account_handle('dy', account_id, account_store=store) is None


def test_unreadable_intent_database_never_grants_claim(account):
    store, account_id = account
    store.db_path.write_bytes(b'not sqlite')
    with pytest.raises(sqlite3.DatabaseError):
        resources.acquire_account_handle('dy', account_id, account_store=store)
    # The failed guard closed its just-acquired descriptor.
    with resources.file_lease(resources.account_lock_path('dy', account_id)) as acquired:
        assert acquired


def test_login_hint_alone_is_not_auth_recovery_proof(account):
    from backend.audit_agent.account_operation_guard import guard_login_recovery
    from backend.audit_agent.account_operation_store import AccountOperationPending
    store, account_id=account
    begin(store,account_id)
    with pytest.raises(AccountOperationPending):
        guard_login_recovery(account_id,'invented-login',account_store=store)


@pytest.mark.parametrize('reentrant', [False, True])
@pytest.mark.parametrize('fault', ['missing', 'corrupt', 'unexpected'])
def test_infrastructure_failure_is_not_ordinary_busy(account, monkeypatch, reentrant, fault):
    from contextlib import nullcontext
    from backend.audit_agent import account_operation_guard
    store, account_id = account
    outer = resources.account_lease('dy', account_id, account_store=store) if reentrant else nullcontext()
    with outer:
        if fault == 'missing':
            store.db_path.unlink()
            error = sqlite3.OperationalError
        elif fault == 'corrupt':
            store.db_path.write_bytes(b'corrupt database')
            error = sqlite3.DatabaseError
        else:
            def broken(*args, **kwargs):
                raise RuntimeError('unexpected guard defect')
            monkeypatch.setattr(account_operation_guard, 'guard_account_operation', broken)
            error = RuntimeError
        with pytest.raises(error):
            with resources.account_lease('dy', account_id, account_store=store):
                pytest.fail('infrastructure failure yielded an acquisition decision')
    with resources.file_lease(resources.account_lock_path('dy', account_id)) as available:
        assert available  # failure unwound its newly acquired FD


def test_login_lease_infrastructure_failure_releases_global_fd(account, monkeypatch):
    import fcntl
    from backend.audit_agent.crawler_login_v2_manager import CrawlerLoginV2Manager
    store, account_id = account
    manager = object.__new__(CrawlerLoginV2Manager)
    manager.store, manager.lease_factory = store, None
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError('offline unavailable database')
    monkeypatch.setattr(resources, 'acquire_account_handle', broken)
    with pytest.raises(sqlite3.OperationalError):
        manager._leases(account_id)
    path = resources.settings.crawler_browser_profile_root / '.resource-locks' / 'login-global.lock'
    with path.open('a+b') as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_proxy_mutation_uses_injected_account_database_pending(account):
    from backend.audit_agent.crawler_route import CollectionRouteError
    store, account_id = account
    begin(store, account_id)
    with pytest.raises(CollectionRouteError, match='PROXY_BUSY'):
        with resources.proxy_mutation_guard('bind', None, account_id, account_store=store):
            pytest.fail('custom-store pending account reached proxy mutation')
    assert store.get_account_operation('operation')['state'] == 'pending'
    store.settle_account_operation('operation', outcome='completed')
    with resources.proxy_mutation_guard('bind', None, account_id, account_store=store):
        pass


def test_rotation_recovery_uses_injected_pending_database(account, monkeypatch):
    from backend.audit_agent.account_rotation import AccountRotationManager
    store, account_id=account
    begin(store,account_id)
    def must_not_claim(*args, **kwargs):
        pytest.fail('pending account reached recovery claim')
    monkeypatch.setattr(store,'claim_recovery',must_not_claim)
    assert AccountRotationManager(store).recover_once(account_id, lambda _: True) is None
    assert store.get_account_operation('operation')['state']=='pending'


@pytest.mark.parametrize('lease_api', ['handle', 'context'])
def test_corrupt_route_database_propagates_instead_of_account_busy(tmp_path, monkeypatch, lease_api):
    route_db = tmp_path / 'corrupt-routes.sqlite3'
    route_db.write_bytes(b'not a sqlite database')
    monkeypatch.setattr(resources.settings, 'request_scheduler_db', route_db)
    monkeypatch.setattr(resources.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(resources.settings, 'crawler_camoufox_state_root', tmp_path / 'browsers')
    store = CrawlerAccountStore(tmp_path / 'accounts.sqlite3')
    account = store.create(platform='dy', display_name='offline')
    with pytest.raises(sqlite3.DatabaseError):
        if lease_api == 'handle':
            resources.acquire_account_handle('dy', account['id'], account_store=store)
        else:
            with resources.account_lease('dy', account['id'], account_store=store):
                pytest.fail('corrupt route database became a busy scan decision')
    with resources.file_lease(resources.account_lock_path('dy', account['id'])) as free:
        assert free
