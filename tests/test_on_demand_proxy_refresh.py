"""TTL refresh through the real demand pool; private DBs and offline echo only."""
import time
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup, busy
from tests.test_collection_recovery_runner import setup
from backend.audit_agent import crawler_route
from backend.audit_agent.config import settings
from backend.audit_agent.crawler_proxy_store import CrawlerProxyStore
from backend.audit_agent.on_demand_accounts import AccountWaitDeferred
from backend.task_admission.store import AdmissionError
from backend.task_admission import resources


@pytest.fixture
def stale(pool_setup, monkeypatch):
    s = pool_setup
    s.pool.sleep = lambda seconds: s.clock.__setitem__(0, s.clock[0]+900000)
    monkeypatch.setattr(settings, 'crawler_safety_enabled', True)
    monkeypatch.setattr(settings, 'crawler_proxy_enabled', True)
    proxies = CrawlerProxyStore(s.accounts, cipher=s.pool.cipher)
    proxy = proxies.create(display_name='offline', endpoint='http://proxy.invalid:8080',
                           expires_at=time.time()+7200)
    ident = s.ids[0]
    proxies.bind(ident, proxy['id'], expected_binding_revision=0)
    proxies.observe_exit(proxy['id'], '203.0.113.10')
    proxies.mark_route_login_validated(ident, expected_binding_revision=1, expected_config_revision=1)
    assert ident in {a['id'] for a in s.accounts.available_accounts('dy')}
    with s.accounts._connect() as db:
        db.execute('UPDATE proxy_resources SET observed_exit_at=?',
                   (time.time()-settings.crawler_exit_observation_ttl-1,))
        db.execute('UPDATE crawler_shared_exits SET observed_at=?',
                   (time.time()-settings.crawler_exit_observation_ttl-1,))
    calls = []
    def echo(bundle, *, checkpoint):
        checkpoint()
        assert resources.inherited_fds()  # actual account/proxy resource handles
        with s.accounts._connect() as db:
            assert db.execute('SELECT state FROM crawler_exit_refreshes WHERE account_id=?',
                              (ident,)).fetchone()[0] == 'claimed'
        calls.append(bundle.account_id)
        return SimpleNamespace(ip='203.0.113.10', observed_at=time.time())
    monkeypatch.setattr(crawler_route, 'get_proxy_store', lambda *args, **kwargs: proxies)
    s.auth.grant_resource(user_id=s.owners[0], resource_type='crawler-proxy',
                          resource_id=proxy['id'], permission='use', actor_user_id=s.owners[0])
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', echo)
    s.proxies, s.proxy, s.echoes = proxies, proxy, calls
    return s


def test_same_exit_refresh_restores_frozen_candidate(stale):
    s = stale
    with s.pool.claim('stale', required_id=s.ids[0]) as claimed:
        assert claimed.account['id'] == s.ids[0]
        claimed.operation.confirm_success()
    assert s.echoes == [s.ids[0]]
    assert not s.pool.refresh_pending(s.ids[0])
    assert s.recovery.snapshot()['launches'] == 0


def test_changed_exit_is_denied_and_not_replayed(stale, monkeypatch):
    s = stale
    def changed(bundle, **kw):
        s.echoes.append(bundle.account_id)
        return SimpleNamespace(ip='203.0.113.11', observed_at=time.time())
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', changed)
    with pytest.raises(crawler_route.CollectionRouteError) as error:
        with s.pool.claim('changed-exit'):
            pytest.fail('fixed-exit anomaly silently switched to healthy B')
    assert error.value.code == 'PROXY_EXIT_CHANGED'
    with pytest.raises(AccountWaitDeferred, match='fixed_exit_not_valid'):
        s.pool.refresh_stale_routes()
    assert s.echoes == [s.ids[0]]
    assert s.ids[0] not in {a['id'] for a in s.accounts.available_accounts('dy')}
    assert s.pool.refresh_pending(s.ids[0])


def test_revoked_or_busy_is_skipped(stale):
    s = stale
    with busy(s.ids[0]):
        s.pool.refresh_stale_routes()
    assert not s.echoes
    s.auth.unregister_crawler_account(s.ids[0])
    s.pool.refresh_stale_routes()
    assert not s.echoes


def test_cancel_during_echo_keeps_claim_and_never_admits(stale, monkeypatch):
    s = stale
    def cancel(bundle, *, checkpoint):
        with s.admission.connect() as db:
            db.execute("UPDATE task_admissions SET decision='CANCELLED'")
        checkpoint()
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', cancel)
    with pytest.raises(AdmissionError) as error:
        s.pool.refresh_stale_routes()
    assert error.value.code == 'EXECUTION_FENCED'
    assert s.pool.refresh_pending(s.ids[0])


def test_frozen_pool_never_expands(stale):
    from backend.audit_agent.collection_recovery import BudgetPlan
    s = stale
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
    s.recovery.freeze('smaller', BudgetPlan(3, tuple(s.ids[1:]), 1))
    s.pool.refresh_stale_routes()
    assert not s.echoes


def test_unknown_finish_not_replayed_or_admitted_even_if_fresh(stale, monkeypatch):
    s = stale
    def unknown(*args):
        raise RuntimeError('unknown finish commit')
    monkeypatch.setattr(s.accounts, 'finish_exit_refresh', unknown)
    with pytest.raises(RuntimeError, match='unknown finish'):
        s.pool.refresh_stale_routes()
    assert s.pool.refresh_pending(s.ids[0])
    assert s.ids[0] in {a['id'] for a in s.accounts.available_accounts('dy')}
    s.pool.sleep = lambda seconds: s.clock.__setitem__(0, s.clock[0]+900000)
    with pytest.raises(AccountWaitDeferred, match='reconcile_original_account_operation'):
        with s.pool.claim('unknown', required_id=s.ids[0]):
            pytest.fail('unknown refresh admitted')
    assert s.echoes == [s.ids[0]]


def test_pending_account_operation_blocks_refresh(stale):
    s = stale
    s.accounts.begin_account_operation(s.ids[0], 'old-op', job_id='old-job', owner_id=s.owners[0])
    s.pool.refresh_stale_routes()
    assert not s.echoes


def test_grant_revoked_under_refresh_lock_skips_io(stale, monkeypatch):
    from contextlib import contextmanager
    from backend.audit_agent import on_demand_accounts
    s = stale
    original = on_demand_accounts.account_lease
    @contextmanager
    def revoke(*args, **kwargs):
        with original(*args, **kwargs) as held:
            if held:
                s.auth.unregister_crawler_account(s.ids[0])
            yield held
    monkeypatch.setattr(on_demand_accounts, 'account_lease', revoke)
    s.pool.refresh_stale_routes()
    assert not s.echoes and not s.pool.refresh_pending(s.ids[0])


def test_refresh_rechecks_shared_guard_before_io(stale):
    from backend.audit_agent.collection_recovery import FailureKind
    s = stale
    s.recovery.shared_fault('shared', account_id=s.ids[0], exit_id='exit', phase='search',
                            signature=FailureKind.RATE_LIMIT, code='http429', until_ms=5000)
    with pytest.raises(AccountWaitDeferred, match='shared_recovery_probe_required'):
        s.pool.refresh_stale_routes()
    assert not s.echoes


def test_unfinished_borrower_keeps_claim_and_account_unavailable(stale, monkeypatch):
    s = stale
    borrowed = []
    def echo(bundle, **kwargs):
        borrow = bundle.borrow()
        borrow.__enter__()
        borrowed.append(borrow)
        return SimpleNamespace(ip='203.0.113.10', observed_at=time.time())
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', echo)
    try:
        s.pool.refresh_stale_routes()
        assert s.pool.refresh_pending(s.ids[0])
        with resources.account_lease('dy', s.ids[0], account_store=s.accounts) as held:
            assert not held
    finally:
        for borrower in borrowed:
            borrower.__exit__(None, None, None)


@pytest.mark.parametrize('during', [False, True])
def test_proxy_acl_revoked_blocks_refresh_commit(stale, monkeypatch, during):
    s = stale
    def revoke():
        with s.auth._connect() as db:
            db.execute("DELETE FROM resource_grants WHERE resource_type='crawler-proxy'")
    if during:
        def echo(bundle, **kwargs):
            s.echoes.append(bundle.account_id)
            revoke()
            return SimpleNamespace(ip='203.0.113.10', observed_at=time.time())
        monkeypatch.setattr(crawler_route, '_run_maintenance_probe', echo)
    else:
        revoke()
    s.pool.refresh_stale_routes()
    assert len(s.echoes) == int(during)
    assert s.ids[0] not in {a['id'] for a in s.accounts.available_accounts('dy')}


def test_runner_pool_wait_refreshes_new_generation_and_resumes_original_work(stale, setup):
    from tests.test_collection_recovery_runner import producer, SUCCESS
    from backend.audit_agent.collection_recovery import BudgetPlan
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = stale
    assert setup is s
    # Initial dispatch has fresh evidence. Only the later resume needs echo.
    s.proxies.observe_exit(s.proxy['id'], '203.0.113.10')
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
    s.recovery.freeze('one-frozen-account', BudgetPlan(3, (s.ids[0],), 1))
    timeout = ('search_timeout', 'unknown', 'homepage', 'PAGE_INITIALIZATION_TIMEOUT')
    read = producer(s, [timeout, timeout, SUCCESS])
    with pytest.raises(RecoveryDeferred) as stopped:
        s.runner.read('original-work', 'search', {'keyword': 'same'}, read)
    assert stopped.value.reason == 'eligible_pool_unavailable'
    before = s.recovery.snapshot()
    original = {key: value['disposition'] for key, value in before['attempts'].items()}
    assert len(s.calls) == 2 and not s.echoes
    assert all(a['status'] == 'settled' for a in before['attempts'].values())
    # A verified credential refresh's persisted post-state; no login or service I/O.
    with s.accounts._connect() as db:
        db.execute('UPDATE crawler_accounts SET auth_state_revision=auth_state_revision+1 WHERE id=?',
                   (s.ids[0],))
        db.execute('UPDATE proxy_resources SET observed_exit_at=?',
                   (time.time()-settings.crawler_exit_observation_ttl-1,))
        db.execute('UPDATE crawler_shared_exits SET observed_at=?',
                   (time.time()-settings.crawler_exit_observation_ttl-1,))
    assert s.ids[0] not in {a['id'] for a in s.accounts.available_accounts('dy')}
    s.runner.reconcile()
    after = s.recovery.snapshot()
    assert s.echoes == [s.ids[0]]
    assert {key: value['disposition'] for key, value in after['attempts'].items()} == original
    assert any(a.get('disposition_resolution', {}).get('reason') == 'authorized_pool_available'
               for a in after['attempts'].values())
    assert s.runner.read('original-work', 'search', {'keyword': 'same'}, read).contents == [{'id': 'one'}]
    final = s.recovery.snapshot()
    assert len(s.calls) == 3 and final['launches'] == 3
    assert final['plan'] == before['plan']
    old_generations = {a['auth_generation'] for a in before['attempts'].values()}
    new_ids = set(final['attempts']) - set(before['attempts'])
    assert len(new_ids) == 1
    newest = final['attempts'][new_ids.pop()]
    assert newest['auth_generation'] not in old_generations
    for key, old in before['attempts'].items():
        assert final['attempts'][key]['auth_generation'] == old['auth_generation']
        assert final['attempts'][key]['disposition'] == old['disposition']
    assert s.runner.read('original-work', 'search', {'keyword': 'same'}, read).contents == [{'id': 'one'}]
    assert len(s.calls) == 3



def reconstructed_runner(s):
    """Fresh controller objects reading only persisted private fixture state."""
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    from backend.audit_agent.on_demand_accounts import OnDemandAccountPool
    recovery = CollectionRecoveryStore(s.recovery.db_path, 'run', 'claim', local_health_check=s.health.check)
    pool = OnDemandAccountPool(ledger_write=lambda method, *args, **kw: method(*args, **kw), accounts=s.accounts, cipher=s.pool.cipher, recovery=recovery,
        execution=s.pool.execution, health=s.health, job_id='job', preferred_id=s.ids[0],
        clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    runner = CollectionRecoveryRunner(pool, recovery, s.health, s.runner.root, s.route,
        s.health.checkpoint, clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    pool.ledger_write = runner._write
    return runner


def test_completed_refresh_wait_survives_controller_reconstruction(stale, setup):
    from tests.test_collection_recovery_runner import producer, SUCCESS
    s = stale
    assert setup is s
    s.pool.refresh_stale_routes(required_id=s.ids[0])
    assert s.recovery.snapshot()['active_wait']['reason'] == 'account_pool'
    assert s.echoes == [s.ids[0]] and not s.pool.refresh_pending(s.ids[0])
    runner = reconstructed_runner(s)
    runner.reconcile()
    assert runner.recovery.snapshot()['active_wait'] is None
    assert runner.read('after-refresh', 'search', {}, producer(s, [SUCCESS])).contents == [{'id': 'one'}]
    assert s.calls == [s.ids[0]] and s.echoes == [s.ids[0]]


@pytest.mark.parametrize('blocker', ['unknown_finish', 'borrower', 'account_revoked', 'proxy_revoked'])
def test_refresh_wait_reconstruction_does_not_authorize_unsafe_read(stale, setup, monkeypatch, blocker):
    from backend.audit_agent.collection_recovery import BudgetPlan
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    from backend.audit_agent import on_demand_accounts
    s = stale
    assert setup is s
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
    s.recovery.freeze('only-account', BudgetPlan(3, (s.ids[0],), 1))
    borrowers = []
    if blocker == 'unknown_finish':
        def fail_finish(*args):
            raise RuntimeError('unknown finish')
        monkeypatch.setattr(s.accounts, 'finish_exit_refresh', fail_finish)
    if blocker == 'borrower':
        def echo(bundle, **kwargs):
            borrow = bundle.borrow()
            borrow.__enter__()
            borrowers.append(borrow)
            return SimpleNamespace(ip='203.0.113.10', observed_at=time.time())
        monkeypatch.setattr(crawler_route, '_run_maintenance_probe', echo)
    try:
        if blocker == 'unknown_finish':
            with pytest.raises(RuntimeError, match='unknown finish'):
                s.pool.refresh_stale_routes()
        else:
            s.pool.refresh_stale_routes()
        if blocker == 'account_revoked':
            s.auth.unregister_crawler_account(s.ids[0])
        if blocker == 'proxy_revoked':
            with s.auth._connect() as db:
                db.execute("DELETE FROM resource_grants WHERE resource_type='crawler-proxy'")
        # New READ exercises the real account and proxy authorization adapter.
        monkeypatch.setattr(on_demand_accounts, 'resolve_account_route', crawler_route.resolve_account_route)
        monkeypatch.setattr(on_demand_accounts, 'authorize_route_owner', crawler_route.authorize_route_owner)
        runner = reconstructed_runner(s)
        if blocker in {'unknown_finish', 'borrower'}:
            with pytest.raises((RecoveryDeferred, AccountWaitDeferred)):
                runner.reconcile()
        else:
            runner.reconcile()
        with pytest.raises((RecoveryDeferred, AccountWaitDeferred, crawler_route.CollectionRouteError)):
            runner.read('after-refresh', 'search', {}, lambda *args: pytest.fail('unsafe READ'))
        assert not s.calls and runner.recovery.snapshot()['launches'] == 0
        if blocker in {'unknown_finish', 'borrower'}:
            assert runner.pool.refresh_pending(s.ids[0])
    finally:
        for borrower in borrowers:
            borrower.__exit__(None, None, None)


@pytest.mark.parametrize('crash', [False, True])
def test_changed_exit_hard_stop_survives_reconstruction_with_healthy_backup(stale, setup, monkeypatch, crash):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = stale
    def changed(bundle, **kwargs):
        return SimpleNamespace(ip='203.0.113.11', observed_at=time.time())
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', changed)
    if crash:
        original = s.pool._refresh_progress
        def stop_write_lost(phase, evidence):
            if phase == 'stop':
                raise RuntimeError('crash after proxy health commit')
            return original(phase, evidence)
        monkeypatch.setattr(s.pool, '_refresh_progress', stop_write_lost)
    with pytest.raises((RuntimeError, crawler_route.CollectionRouteError)):
        s.pool.refresh_stale_routes()
    assert s.ids[1] in {a['id'] for a in s.accounts.available_accounts('dy')}
    runner = reconstructed_runner(s)
    for operation in (runner.reconcile, lambda: runner.read('after-exit-change', 'search', {},
                      lambda *args: pytest.fail('hard stop switched to healthy B'))):
        with pytest.raises(RecoveryDeferred) as caught:
            operation()
        assert caught.value.reason == 'fixed_exit_not_valid'
    assert not s.calls and runner.recovery.snapshot()['launches'] == 0


def test_unfinished_refresh_binding_cannot_be_erased_by_replaced_proxy_revision(stale, setup, monkeypatch):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = stale
    def unknown(*args):
        raise RuntimeError('finish lost')
    monkeypatch.setattr(s.accounts, 'finish_exit_refresh', unknown)
    with pytest.raises(RuntimeError):
        s.pool.refresh_stale_routes()
    with s.accounts._connect() as db:
        db.execute("UPDATE crawler_exit_refreshes SET claim='different-claim'")
        db.execute('UPDATE proxy_resources SET config_revision=config_revision+1')
    runner = reconstructed_runner(s)
    with pytest.raises((RecoveryDeferred, AccountWaitDeferred)) as caught:
        runner.read('new-work', 'search', {}, lambda *args: pytest.fail('unknown start ignored'))
    assert caught.value.reason == 'reconcile_original_account_operation'
    assert not s.calls


def test_foreign_refresh_failure_does_not_poison_this_run(stale, setup):
    from tests.test_collection_recovery_runner import producer, SUCCESS
    s = stale
    # Another Run owned this refresh; this Run has no pre-echo binding to it.
    foreign_claim = s.accounts.claim_exit_refresh(s.ids[0])
    assert foreign_claim
    s.proxies.set_health(s.proxy['id'], status='exit_changed', stop_reason='PROXY_EXIT_CHANGED')
    runner = reconstructed_runner(s)
    assert not runner.pool.check_refresh_stops(runner.recovery.snapshot())
    assert runner.read('different-work', 'search', {}, producer(s, [SUCCESS])).contents == [{'id': 'one'}]
    assert s.calls[0] != s.ids[0]


@pytest.mark.parametrize('committed', [False, True])
def test_refresh_start_unknown_requires_exact_receipt_before_echo(stale, monkeypatch, committed):
    from backend.audit_agent.collection_recovery_store import RecoveryCommitUnknown
    s = stale
    original = s.recovery.progress
    def unknown_start(token, **kwargs):
        if kwargs['progress_id'].endswith(':start'):
            commit = s.recovery._commit
            def lost(db):
                if committed:
                    commit(db)
                raise RuntimeError('start commit ack lost')
            monkeypatch.setattr(s.recovery, '_commit', lost)
            try:
                return original(token, **kwargs)
            finally:
                monkeypatch.setattr(s.recovery, '_commit', commit)
        return original(token, **kwargs)
    monkeypatch.setattr(s.recovery, 'progress', unknown_start)
    if committed:
        s.pool.refresh_stale_routes()
        assert s.echoes == [s.ids[0]] and not s.pool.refresh_pending(s.ids[0])
    else:
        with pytest.raises(RecoveryCommitUnknown):
            s.pool.refresh_stale_routes()
        assert not s.echoes and s.pool.refresh_pending(s.ids[0])



@pytest.mark.parametrize('replace_config', [False, True])
def test_cleanup_uncertain_cannot_clear_crashed_refresh_exit_stop(stale, setup, monkeypatch, replace_config):
    import fcntl
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = stale
    def changed(bundle, **kwargs):
        return SimpleNamespace(ip='203.0.113.11', observed_at=time.time())
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', changed)
    original = s.pool._refresh_progress
    def crash(phase, evidence):
        if phase == 'stop':
            raise RuntimeError('crash before Run stop receipt')
        return original(phase, evidence)
    monkeypatch.setattr(s.pool, '_refresh_progress', crash)
    with pytest.raises(RuntimeError, match='crash before'):
        s.pool.refresh_stale_routes()
    # Real recovery entry: fresh independent account FD plus Profile fence,
    # then release_admissions_for_stopped_account marks claimed -> uncertain.
    profile = settings.crawler_browser_profile_root / crawler_route.route_contract().derive_profile_key(s.ids[0])
    profile.mkdir(parents=True, exist_ok=True)
    with resources.account_lock_path('dy', s.ids[0]).open('a+b') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        crawler_route.reconcile_stopped_route_admissions(s.accounts, s.ids[0], handle)
    with s.accounts._connect() as db:
        assert db.execute('SELECT state FROM crawler_exit_refreshes WHERE account_id=?',
                          (s.ids[0],)).fetchone()[0] == 'uncertain'
        if replace_config:
            db.execute('UPDATE proxy_resources SET config_revision=config_revision+1')
    assert s.ids[1] in {a['id'] for a in s.accounts.available_accounts('dy')}
    runner = reconstructed_runner(s)
    reason = 'reconcile_original_account_operation' if replace_config else 'fixed_exit_not_valid'
    for operation in (runner.reconcile, lambda: runner.read('after-cleanup', 'search', {},
                      lambda *args: pytest.fail('cleanup authorized healthy B'))):
        with pytest.raises((RecoveryDeferred, AccountWaitDeferred)) as caught:
            operation()
        assert caught.value.reason == reason
    assert not s.calls and runner.recovery.snapshot()['launches'] == 0
