"""Real account flocks/authorization/ledger; Route probes and platform are absent."""
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import fcntl
import selectors
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from backend.audit_agent import on_demand_accounts as module
from backend.audit_agent.account_operation_guard import (
    register_account_operation_borrower, register_account_operation_bundle,
)
from backend.audit_agent.account_operation_store import AccountOperationPending, AccountOperationStore
from backend.audit_agent.auth_state_cipher import AuthStateCipher
from backend.audit_agent.collection_recovery import BudgetPlan
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.audit_agent.crawler_login_operation_store import CrawlerLoginOperationStore
from backend.audit_agent.crawler_route import CollectionRouteError
from backend.application_auth.store import AuthStore
from backend.investigation_creation.errors import LeaseLostError
from backend.task_admission import resources
from backend.task_admission.store import AdmissionError, AdmissionStore


@pytest.fixture
def pool_setup(tmp_path, monkeypatch):
    for name, value in dict(task_resource_lock_dir=tmp_path/'locks',
        crawler_browser_profile_root=tmp_path/'profiles', crawler_camoufox_state_root=tmp_path/'browsers',
        request_scheduler_db=tmp_path/'requests.db', app_auth_db=tmp_path/'auth.db',
        app_auth_mode='required', crawler_proxy_enabled=False).items():
        monkeypatch.setattr(resources.settings, name, value)
    auth = AuthStore(tmp_path/'auth.db')
    owners = [auth.create_user(username=name, password='offline test password',
        activation_mode='created_at')['id'] for name in ('alice-pool', 'bravo-pool')]
    accounts = CrawlerAccountStore(tmp_path/'accounts.db')
    cipher = AuthStateCipher(Fernet.generate_key())
    ids = []
    for name in 'ABC':
        account = accounts.create(platform='dy', display_name=name)
        ident = account['id']
        accounts.save_douyin_auth_state(ident, cipher.encrypt({'cookies': []}), 'identity-' + name)
        with accounts._connect() as db:
            db.execute("UPDATE crawler_accounts SET profile_engine='camoufox',profile_generation=?,"
                       "auth_source_generation=? WHERE id=?", ('generation-'+name, 'generation-'+name, ident))
        auth.register_crawler_account(ident, owners[0])
        ids.append(ident)
    control = tmp_path/'control.db'
    admission = AdmissionStore(control, auth_db=auth.db_path, account_db=accounts.db_path, enabled=True)
    with admission.connect() as db:
        admission.reserve(db, owner=owners[0], task_id='run', kind='investigation', key='task',
                          payload={'platform':'dy'}, job_id='job')
        db.execute("CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT)")
        db.execute("INSERT INTO investigation_runs VALUES('run','claim','RUNNING')")
        db.execute("UPDATE task_admissions SET resource_account_id=? WHERE task_id='run'", (ids[0],))
    admission.start('run', 'claim')
    class Health:
        store = SimpleNamespace(db_path=control)
        run_id, claim_token = 'run', 'claim'
        def check(self):
            pass
        def checkpoint(self):
            with sqlite3.connect(control) as db:
                row = db.execute("SELECT 1 FROM investigation_runs WHERE id='run' AND claim_token='claim' AND status='RUNNING'").fetchone()
            if not row:
                raise LeaseLostError('test claim replaced')
    health = Health()
    CollectionRecoveryStore.install(control)
    recovery = CollectionRecoveryStore(control, 'run', 'claim', local_health_check=health.check)
    recovery.freeze('freeze', BudgetPlan(3, tuple(ids), 1))
    clock = [1000]
    route_checks = []
    monkeypatch.setattr(module, 'resolve_account_route', lambda ident, **kw:
        SimpleNamespace(route_mode='legacy_direct', proxy_id=None))
    monkeypatch.setattr(module, 'authorize_route_owner', lambda ident, proxy, owner, **kw:
                        route_checks.append((ident, owner)))
    pool = module.OnDemandAccountPool(ledger_write=lambda method, *args, **kw: method(*args, **kw), accounts=accounts, cipher=cipher, recovery=recovery,
        execution=(admission,'run','claim'), health=health, job_id='job', preferred_id=ids[0],
        clock_ms=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0]+int(seconds*1000)))
    return SimpleNamespace(pool=pool, ids=ids, auth=auth, owners=owners, accounts=accounts,
        admission=admission, recovery=recovery, health=health, clock=clock, route_checks=route_checks)


@contextmanager
def busy(*ids):
    script = """import fcntl,sys,pathlib
handles=[]
for name in sys.argv[1:]:
 p=pathlib.Path(name);p.parent.mkdir(parents=True,exist_ok=True)
 h=p.open('a+b');fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB);handles.append(h)
print('ready',flush=True);sys.stdin.read()
"""
    child = subprocess.Popen([sys.executable, '-c', script,
        *(str(resources.account_lock_path('dy', ident)) for ident in ids)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    def release():
        if child.poll() is None:
            child.communicate('', timeout=5)
        assert child.returncode == 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            assert selector.select(5)
        assert child.stdout.readline().strip() == 'ready'
        yield release
    finally:
        release()


def test_cancelled_drained_claim_hands_pending_to_verified_login(pool_setup):
    s = pool_setup
    account = s.ids[0]
    owner = s.owners[0]
    borrower = SimpleNamespace(account_id=account, _active=True, _bundle=SimpleNamespace(pass_fds=()))
    with pytest.raises(AccountOperationPending):
        with s.pool.claim('detail') as claimed:
            token = claimed.operation.token
            register_account_operation_borrower(borrower)
            raise RuntimeError('detail outcome unknown')

    def login_handle():
        return resources.acquire_account_handle('dy', account, account_store=s.accounts,
                                                auth_recovery=True, recover_stopped=True)

    s.admission.cancel('run', owner)
    borrower._active = False
    assert login_handle() is None  # Cancellation requested; execution is still reserved.
    borrower._active = True
    assert s.admission.settle('run', stopped=True)
    assert login_handle() is None  # Terminal task, but an operation still borrows the route.
    borrower._active = False
    deadline = time.monotonic() + 3
    while (handle := login_handle()) is None:
        assert time.monotonic() < deadline, 'the drained account is still locked'
        time.sleep(.02)

    logins = CrawlerLoginOperationStore(s.accounts, s.pool.cipher)
    for stage in ('cancelled', 'failed', 'committed'):
        with handle:
            login = logins.begin(account_id=account, owner_user_id=owner, application_session_id='session',
                                 owner_token_hash='owner', request_key_hash=stage, request_fingerprint=stage)
            AccountOperationStore(s.accounts).record_stopped(account, login['id'], handle)
            if stage == 'committed':
                logins.mark_stage(login['id'], 'profile_ready', profile_authority_established=1)
                logins.commit_auth(login['id'], 'new-offline-state', 'identity-A')
                break
            logins.mark_stage(login['id'], stage)
        assert s.accounts.get_account_operation(token)['state'] == 'pending'
        assert resources.acquire_account_handle('dy', account, account_store=s.accounts) is None
        handle = login_handle()
        assert handle is not None
    assert s.accounts.get_account_operation(token)['state'] == 'recovered'


@pytest.mark.parametrize('remaining', ['issued_route', 'open_browser'])
def test_cancelled_claim_keeps_physical_lock_until_route_and_browser_stop(pool_setup, remaining, monkeypatch):
    s = pool_setup
    account = s.ids[0]
    # Drive this owner's maintenance polls explicitly so the background thread
    # cannot race the independent flock observation.
    held_bundles = set()
    retain = resources._retain_failed_drain

    def retain_for_poll(bundle):
        if bundle.account_id == account:
            held_bundles.add(bundle)
        else:
            retain(bundle)

    monkeypatch.setattr(resources, '_retain_failed_drain', retain_for_poll)
    with ExitStack() as active:
        with pytest.raises(AccountOperationPending):
            with s.pool.claim('detail') as claimed:
                route = resources.ExecutionLeaseBundle('job', s.owners[0], account)
                route.account_store = s.accounts
                assert route.acquire()
                register_account_operation_bundle(route)
                assert route.close()

                if remaining == 'issued_route':
                    db = active.enter_context(closing(sqlite3.connect(resources.settings.request_scheduler_db,
                                                                      isolation_level=None)))
                    db.execute('CREATE TABLE route_operations(account_id TEXT, state TEXT, child_pgid INTEGER)')
                    db.execute("INSERT INTO route_operations VALUES (?, 'issued', NULL)", (account,))
                    active.callback(db.execute, "UPDATE route_operations SET state='ended' WHERE account_id=?", (account,))
                else:
                    profile = resources.settings.crawler_camoufox_state_root / 'profiles' / resources.digest('dy:' + account)
                    profile.mkdir(parents=True, exist_ok=True)
                    browser_lock = active.enter_context((profile / 'adapter.lock').open('a+b'))
                    fcntl.flock(browser_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise RuntimeError('detail outcome unknown')

        s.admission.cancel('run', s.owners[0])
        assert s.admission.settle('run', stopped=True)
        # A poll accepts at most one closer. A second poll can release the FD.
        owner_bundle, = held_bundles
        for _ in range(2):
            owner_bundle.poll_close()
        with resources.account_lock_path('dy', account).open('a+b') as observer:
            with pytest.raises(BlockingIOError):
                fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)

    owner_bundle.poll_close()
    assert owner_bundle.poll_close()
    with resources.account_lock_path('dy', account).open('a+b') as observer:
        fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert s.accounts.get_account_operation(claimed.operation.token)['state'] == 'pending'


def test_failure_without_user_cancellation_retains_unknown_claim(pool_setup):
    s = pool_setup
    with pytest.raises(AccountOperationPending):
        with s.pool.claim('detail') as claimed:
            raise RuntimeError('unknown')
    assert s.admission.settle('run', stopped=True, reason='interrupted')
    try:
        assert resources.acquire_account_handle('dy', claimed.account['id'], account_store=s.accounts,
                                                auth_recovery=True, recover_stopped=True) is None
        assert s.accounts.get_account_operation(claimed.operation.token)['state'] == 'pending'
    finally:
        claimed.operation.confirm_non_auth_failure()


@pytest.mark.parametrize('occupied', [1, 2])
def test_busy_skipped_and_only_one_usable_account_is_leased(pool_setup, occupied):
    s = pool_setup
    with busy(*s.ids[:occupied]):
        with s.pool.claim('search') as claimed:
            assert claimed.account['id'] in s.ids[occupied:]
            for other in set(s.ids[occupied:]) - {claimed.account['id']}:
                # A separate process can claim every unused backup.
                with busy(other):
                    pass
            claimed.operation.confirm_success()
    assert s.recovery.snapshot()['auth_failures'] == 0
    assert s.recovery.snapshot()['launches'] == 0  # executor, not scanning, reserves launches
    assert len(s.route_checks) == 1


def test_all_busy_rechecks_then_ends_wait_before_business_body(pool_setup):
    s = pool_setup
    with busy(*s.ids) as release:
        def sleep(seconds):
            s.clock[0] += int(seconds * 1000)
            release()
        s.pool.sleep = sleep
        with s.pool.claim('search') as claimed:
            assert s.recovery.snapshot()['wait_used_ms'] == 1000
            assert s.recovery.snapshot()['active_wait'] is None
            s.clock[0] += 100_000  # normal collection is not waiting
            claimed.operation.confirm_success()
    assert s.recovery.snapshot()['wait_used_ms'] == 1000


def test_all_busy_exhausts_only_remaining_durable_wait_without_failing_run(pool_setup):
    s = pool_setup
    s.recovery.wait('earlier-begin', event='begin', now_ms=1000, reason='resource')
    s.recovery.wait('earlier-end', event='end', now_ms=3_599_000, reason='resource')
    s.clock[0] = 3_599_000
    with busy(*s.ids), pytest.raises(module.AccountWaitDeferred) as error:
        with s.pool.claim('search'):
            pytest.fail('busy pool acquired')
    assert error.value.reason == 'wait_budget_exhausted'
    assert s.clock[0] == 3_601_000
    state = s.recovery.snapshot()
    assert state['wait_used_ms'] == 3_600_000 and state['auth_failures'] == 0
    with sqlite3.connect(s.recovery.db_path) as db:
        assert db.execute('SELECT status FROM investigation_runs').fetchone()[0] == 'RUNNING'


def test_cancel_during_wait_stops_rescan_without_any_account_intent(pool_setup):
    s = pool_setup
    def cancel(seconds):
        s.clock[0] += int(seconds * 1000)
        with s.admission.connect() as db:
            db.execute("UPDATE task_admissions SET decision='CANCELLED'")
    s.pool.sleep = cancel
    with busy(*s.ids), pytest.raises(AdmissionError) as error:
        with s.pool.claim('search'):
            pytest.fail('cancelled collection started')
    assert error.value.code == 'EXECUTION_FENCED'
    assert not s.route_checks


def test_revoked_primary_does_not_revoke_task_or_authorize_other_users_account(pool_setup):
    s = pool_setup
    s.auth.unregister_crawler_account(s.ids[0])
    s.auth.unregister_crawler_account(s.ids[2])
    s.auth.register_crawler_account(s.ids[2], s.owners[1])
    with s.pool.claim('search') as claimed:
        assert claimed.account['id'] == s.ids[1]
        claimed.operation.confirm_success()
    assert s.route_checks == [(s.ids[1], s.owners[0])]


def test_grant_rechecked_after_account_lock(pool_setup, monkeypatch):
    s = pool_setup
    real = module.account_lease
    @contextmanager
    def revoke_after_lock(platform, ident, **kwargs):
        with real(platform, ident, **kwargs) as held:
            if held and ident == s.ids[0]:
                s.auth.unregister_crawler_account(ident)
            yield held
    monkeypatch.setattr(module, 'account_lease', revoke_after_lock)
    with s.pool.claim('search') as claimed:
        assert claimed.account['id'] != s.ids[0]
        claimed.operation.confirm_success()
    assert not s.accounts.pending_account_operations(s.ids[0])


def test_changed_exit_is_not_bypassed_by_next_account(pool_setup, monkeypatch):
    s = pool_setup
    def changed(*args, **kwargs):
        raise CollectionRouteError('PROXY_EXIT_CHANGED')
    monkeypatch.setattr(module, 'resolve_account_route', changed)
    with pytest.raises(CollectionRouteError) as error:
        with s.pool.claim('search'):
            pytest.fail('invalid exit collected')
    assert error.value.code == 'PROXY_EXIT_CHANGED'
    assert not s.route_checks


def test_known_shared_cooldown_does_not_scan_accounts(pool_setup):
    from backend.audit_agent.collection_recovery import FailureKind
    s = pool_setup
    s.recovery.shared_fault('shared', account_id=s.ids[0], exit_id='exit', phase='search',
                            signature=FailureKind.RATE_LIMIT, code='http429', until_ms=5000)
    with pytest.raises(module.AccountWaitDeferred) as error:
        with s.pool.claim('search'):
            pytest.fail('shared cooldown bypassed')
    assert error.value.reason == 'shared_recovery_probe_required'
    assert not s.route_checks


@pytest.mark.parametrize('change', ['account_grant', 'cancel'])
def test_authority_change_after_intent_never_reaches_body_or_leaks_pending(pool_setup, monkeypatch, change):
    s = pool_setup
    begin = s.accounts.begin_account_operation
    def changed(ident, *args, **kwargs):
        result = begin(ident, *args, **kwargs)
        if ident == s.ids[0]:
            if change == 'account_grant':
                s.auth.unregister_crawler_account(ident)
            else:
                with s.admission.connect() as db:
                    db.execute("UPDATE task_admissions SET decision='CANCELLED'")
        return result
    monkeypatch.setattr(s.accounts, 'begin_account_operation', changed)
    if change == 'cancel':
        with pytest.raises(AdmissionError):
            with s.pool.claim('search'):
                pytest.fail('cancelled operation started')
    else:
        with s.pool.claim('search') as claimed:
            assert claimed.account['id'] != s.ids[0]
            claimed.operation.confirm_success()
    assert all(not s.accounts.pending_account_operations(ident) for ident in s.ids)


def test_run_generation_isolation_excludes_account_without_resetting_other_budget(pool_setup):
    s = pool_setup
    a = s.accounts.get(s.ids[0])
    s.recovery.auth_failure('auth', account_id=a['id'],
        auth_generation=module.account_auth_generation(a), cooldown_until_ms=0)
    with s.pool.claim('search') as claimed:
        assert claimed.account['id'] != a['id']
        claimed.operation.confirm_success()
    assert s.recovery.snapshot()['auth_failures'] == 1


def test_run_local_operation_tokens_do_not_collide_across_tasks(pool_setup):
    s = pool_setup
    with s.pool.claim('search') as first:
        first_token = first.operation.token
        first.operation.confirm_success()
    # The first task has stopped safely; its historical intent remains in the
    # shared account DB when the user starts a later task with the same token.
    assert s.admission.settle('run', stopped=True)
    with s.admission.connect() as db:
        db.execute("UPDATE investigation_runs SET status='CANCELLED' WHERE id='run'")
        s.admission.reserve(db, owner=s.owners[0], task_id='run-two', kind='investigation',
            key='task-two', payload={'platform': 'dy'}, job_id='job-two')
        db.execute("INSERT INTO investigation_runs VALUES('run-two','claim-two','RUNNING')")
        db.execute("UPDATE task_admissions SET resource_account_id=? WHERE task_id='run-two'",
                   (s.ids[0],))
    s.admission.start('run-two', 'claim-two')
    def checkpoint():
        with sqlite3.connect(s.recovery.db_path) as db:
            assert db.execute("SELECT 1 FROM investigation_runs WHERE id='run-two' "
                              "AND claim_token='claim-two' AND status='RUNNING'").fetchone()
    health = SimpleNamespace(store=s.health.store, run_id='run-two', claim_token='claim-two',
                             check=lambda: None, checkpoint=checkpoint)
    recovery = CollectionRecoveryStore(s.recovery.db_path, 'run-two', 'claim-two',
                                        local_health_check=health.check)
    recovery.freeze('freeze', BudgetPlan(3, tuple(s.ids), 1))
    pool = module.OnDemandAccountPool(ledger_write=lambda method, *args, **kw: method(*args, **kw), accounts=s.accounts, cipher=s.pool.cipher,
        recovery=recovery, execution=(s.admission, 'run-two', 'claim-two'), health=health,
        job_id='job-two', preferred_id=s.ids[0], clock_ms=lambda: s.clock[0])
    with pool.claim('search') as second:
        assert second.account['id'] == first.account['id']
        assert second.operation.token != first_token
        second.operation.confirm_success()
    assert s.accounts.get_account_operation(first_token)['job_id'] == 'job'
    assert s.accounts.get_account_operation(second.operation.token)['job_id'] == 'job-two'
