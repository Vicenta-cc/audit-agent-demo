"""Durable operation outcomes fence new claims across failures and generations."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import time

import pytest

from backend.audit_agent.account_operation_store import (
    AccountOperationConflict, AccountOperationPending, guard_account_operations,
)
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.audit_agent.crawler_login_operation_store import CrawlerLoginOperationStore
from backend.audit_agent.auth_state_cipher import AuthStateCipher
from crawler_auth_fixtures import mark_camoufox_login_verified


@pytest.fixture
def active(tmp_path):
    store = CrawlerAccountStore(tmp_path / 'nondefault-account.db')
    account = store.create(platform='dy', display_name='fixture', platform_account_id='identity')
    store.save_douyin_auth_state(account['id'], 'offline-encrypted-state', 'identity')
    account = mark_camoufox_login_verified(store, account['id'])
    return store, account


def begin(active, token='operation', **kwargs):
    store, account = active
    return store.begin_account_operation(account['id'], token,
        job_id='job', owner_id='owner', **kwargs)


def test_begin_is_identity_bound_and_idempotent(active):
    store, account = active
    first = begin(active)
    assert begin(active) == first
    with pytest.raises(AccountOperationConflict):
        store.begin_account_operation(account['id'], 'operation', job_id='other', owner_id='owner')
    with pytest.raises(AccountOperationPending):
        begin(active, 'different-operation')
    assert len(store.pending_account_operations(account['id'])) == 1
    guard_account_operations(store.db_path, account['id'], allowed_token='operation')
    with pytest.raises(AccountOperationPending):
        guard_account_operations(store.db_path, account['id'])
    with pytest.raises(AccountOperationPending):
        guard_account_operations(store.db_path, account['id'], allowed_token='different-operation')


@pytest.mark.parametrize('outcome', ['completed', 'cancelled', 'non_auth_error'])
def test_known_non_auth_outcomes_do_not_expire_or_permanently_block(active, outcome):
    store, account = active
    begin(active)
    result = store.settle_account_operation('operation', outcome=outcome)
    assert result['state'] == outcome
    assert store.settle_account_operation('operation', outcome=outcome) == result
    assert store.get(account['id']) == account
    guard_account_operations(store.db_path, account['id'])
    assert begin(active, 'next')['state'] == 'pending'


def test_auth_failure_and_intent_resolve_in_one_transaction(active):
    store, account = active
    begin(active)
    result = store.settle_account_operation('operation', outcome='auth_failed', message='offline expired')
    saved = store.get(account['id'])
    assert saved['status'] == 'expired'
    assert saved['auth_state_revision'] == account['auth_state_revision'] + 1
    assert result['state'] == 'auth_failed'
    assert result['result_auth_revision'] == saved['auth_state_revision']
    assert not store.pending_account_operations(account['id'])
    assert store.settle_account_operation('operation', outcome='auth_failed') == result
    assert store.get(account['id'])['auth_state_revision'] == saved['auth_state_revision']


def test_failure_after_account_update_rolls_back_both_facts(active):
    store, account = active
    begin(active)
    with store._connect() as conn:
        conn.execute("""CREATE TRIGGER abort_intent BEFORE UPDATE ON crawler_account_operations
            BEGIN SELECT RAISE(ABORT, 'offline intent persistence failure'); END""")
    with pytest.raises(sqlite3.DatabaseError, match='offline intent'):
        store.settle_account_operation('operation', outcome='auth_failed')
    assert store.get(account['id']) == account
    assert store.get_account_operation('operation')['state'] == 'pending'
    with pytest.raises(AccountOperationPending):
        guard_account_operations(store.db_path, account['id'])


def test_busy_creation_does_not_start_and_busy_settlement_stays_pending(active):
    store, account = active
    writer = sqlite3.connect(store.db_path)
    try:
        writer.execute('BEGIN IMMEDIATE')
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            begin(active)
        assert time.monotonic() - started < .5
        writer.rollback()
        assert store.get_account_operation('operation') is None
        begin(active)
        writer.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            store.settle_account_operation('operation', outcome='auth_failed')
        # Reads still see the pre-commit protection while the unrelated writer holds.
        assert store.get_account_operation('operation')['state'] == 'pending'
        with pytest.raises(AccountOperationPending):
            guard_account_operations(store.db_path, account['id'])
    finally:
        writer.rollback(); writer.close()
    assert store.get(account['id']) == account
    assert store.settle_account_operation('operation', outcome='auth_failed')['state'] == 'auth_failed'


@pytest.mark.parametrize('phase', ['begin', 'settle'])
def test_unknown_commit_is_reconciled_by_same_operation_token(active, monkeypatch, phase):
    store, account = active
    if phase == 'settle':
        begin(active)
    class UnknownCommit(sqlite3.Connection):
        def __exit__(self, *args):
            result = super().__exit__(*args)
            if args[0] is None:
                raise OSError('offline response lost after commit')
            return result
    original = store._connect
    def connect(*, timeout=5):
        conn = sqlite3.connect(store.db_path, timeout=timeout, factory=UnknownCommit)
        conn.row_factory = sqlite3.Row
        return conn
    monkeypatch.setattr(store, '_connect', connect)
    with pytest.raises(OSError, match='after commit'):
        if phase == 'begin':
            begin(active)
        else:
            store.settle_account_operation('operation', outcome='auth_failed')
    monkeypatch.setattr(store, '_connect', original)
    result = store.get_account_operation('operation')
    if phase == 'begin':
        assert result['state'] == 'pending'
        assert begin(active) == result
    else:
        assert result['state'] == 'auth_failed'
        assert store.get(account['id'])['auth_state_revision'] == account['auth_state_revision'] + 1
        assert store.settle_account_operation('operation', outcome='auth_failed') == result


@pytest.mark.parametrize('change', ['revision', 'generation'])
def test_old_operation_cannot_overwrite_new_authentication(active, change):
    store, account = active
    begin(active)
    with store._connect() as conn:
        if change == 'revision':
            conn.execute('UPDATE crawler_accounts SET auth_state_revision=auth_state_revision+1 WHERE id=?', (account['id'],))
        else:
            conn.execute("UPDATE crawler_accounts SET profile_generation='new-generation' WHERE id=?", (account['id'],))
    current = store.get(account['id'])
    with pytest.raises(AccountOperationConflict):
        store.settle_account_operation('operation', outcome='auth_failed')
    assert store.get(account['id']) == current
    assert store.get_account_operation('operation')['state'] == 'pending'


def test_auth_failure_does_not_erase_independent_platform_risk(active):
    store, account = active
    begin(active)
    store.mark_cooldown(account['id'], 'platform verification', '2099-01-01', failure_kind='verify')
    saved = store.get(account['id'])
    store.settle_account_operation('operation', outcome='auth_failed')
    result = store.get(account['id'])
    assert result['status'] == 'expired'
    for name in ('failure_kind', 'last_error', 'cooldown_until', 'risk_count'):
        assert result[name] == saved[name]


def test_migration_is_additive_concurrent_and_preserves_pending(active):
    store, account = active
    first = begin(active)
    with ThreadPoolExecutor(max_workers=6) as pool:
        copies = list(pool.map(lambda _: CrawlerAccountStore(store.db_path), range(12)))
    assert all(copy.get_account_operation('operation') == first for copy in copies)
    assert store.get(account['id']) == account
    with store._connect() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert 'crawler_account_operations' in tables


def test_readonly_guard_does_not_create_missing_database_or_schema(tmp_path):
    missing = tmp_path / 'not-created.db'
    with pytest.raises(sqlite3.OperationalError):
        guard_account_operations(missing, 'account')
    assert not missing.exists()
    old = tmp_path / 'legacy.db'
    with sqlite3.connect(old) as conn:
        conn.execute('CREATE TABLE legacy (id INTEGER)')
    guard_account_operations(old, 'account')
    with sqlite3.connect(old) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='crawler_account_operations'").fetchone()


def test_verified_login_commit_is_required_to_resolve_pending(active):
    store, account = active
    begin(active)
    operations = CrawlerLoginOperationStore(store, AuthStateCipher('offline-key'))
    login = operations.begin(account_id=account['id'], owner_user_id='owner',
        application_session_id='session', owner_token_hash='owner', request_key_hash='login',
        request_fingerprint='login')
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(AccountOperationConflict):
            store.resolve_account_operations_after_auth(conn, account['id'],
                expected_auth_revision=login['expected_auth_revision'],
                profile_generation=login['profile_generation'], login_operation_id=login['id'])
    assert store.get_account_operation('operation')['state'] == 'pending'
    from backend.task_admission import resources
    from backend.audit_agent.account_operation_store import AccountOperationStore
    handle = resources.acquire_account_handle('dy', account['id'], account_store=store, auth_recovery=True)
    assert handle is not None
    try:
        AccountOperationStore(store).record_stopped(account['id'], login['id'], handle)
    finally:
        handle.close()
    operations.mark_stage(login['id'], 'profile_ready', profile_authority_established=1)
    committed = operations.commit_auth(login['id'], 'new-offline-state', 'identity')
    assert store.get_account_operation('operation')['state'] == 'recovered'
    # Repeated recovery is a no-op after the atomic login commit.
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        count = store.resolve_account_operations_after_auth(conn, account['id'],
            expected_auth_revision=login['expected_auth_revision'],
            profile_generation=login['profile_generation'], login_operation_id=login['id'])
    assert count == 0
    intent = store.get_account_operation('operation')
    assert intent['state'] == 'recovered'
    assert intent['recovery_operation_id'] == login['id']
    assert intent['result_auth_revision'] == committed['result']['account']['auth_state_revision']
    with pytest.raises(AccountOperationConflict):
        store.settle_account_operation('operation', outcome='auth_failed')
    assert store.get(account['id'])['status'] == 'active'
    guard_account_operations(store.db_path, account['id'])
    assert begin(active, 'fresh')['state'] == 'pending'


def test_no_pending_recovery_preserves_legacy_login_path(active):
    store, account = active
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        assert store.resolve_account_operations_after_auth(conn, account['id'],
            expected_auth_revision=-1, profile_generation='unused',
            login_operation_id='no-login-needed') == 0


def test_auth_failure_preserves_admin_disabled_state(active):
    store, account = active
    begin(active)
    with store._connect() as conn:
        conn.execute("UPDATE crawler_accounts SET status='disabled' WHERE id=?", (account['id'],))
    store.settle_account_operation('operation', outcome='auth_failed')
    assert store.get(account['id'])['status'] == 'disabled'
    assert store.get_account_operation('operation')['state'] == 'auth_failed'


def test_verified_login_without_old_profile_stop_proof_cannot_clear_pending(active):
    store, account=active
    begin(active)
    operations=CrawlerLoginOperationStore(store, AuthStateCipher('offline-key'))
    login=operations.begin(account_id=account['id'], owner_user_id='owner',
        application_session_id='session',owner_token_hash='owner',request_key_hash='proof-required',request_fingerprint='proof-required')
    operations.mark_stage(login['id'],'profile_ready',profile_authority_established=1)
    with pytest.raises(AccountOperationConflict):
        operations.commit_auth(login['id'],'new-cipher','identity')
    assert store.get_account_operation('operation')['state']=='pending'
    assert store.get(account['id'])['auth_state_revision']==account['auth_state_revision']


def test_pending_for_job_checks_all_accounts_and_exact_owner(active):
    from backend.audit_agent.account_operation_store import AccountOperationStore
    store, account = active
    begin(active)
    other = store.create(platform='dy', display_name='second')
    store.save_douyin_auth_state(other['id'], 'other-cipher', 'other-identity')
    store.begin_account_operation(other['id'], 'second', job_id='job', owner_id='owner')
    intents = AccountOperationStore(store)
    assert {r['operation_token'] for r in intents.pending_for_job('job', 'owner')} == {'operation', 'second'}
    assert intents.pending_for_job('job', 'different-owner') == []
    assert intents.pending_for_job('different-job', 'owner') == []
    store.settle_account_operation('operation', outcome='completed')
    assert [r['operation_token'] for r in intents.pending_for_job('job', 'owner')] == ['second']
