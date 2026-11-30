"""Continuation keeps the original authority and committed operation identities."""
from contextlib import closing
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.test_crawler_authority_browser_busy import pinned
from tests.test_camoufox_direct_route import direct
from tests.test_crawler_authority_database_busy import managed, MEDIA, REQUEST_ID, assert_accounting


@pytest.mark.parametrize('hold', [3, 6, 8])
def test_independent_writer_recovers_same_route_without_restarting(pinned, monkeypatch, hold):
    route, client, owner = pinned
    future = time.time() + 275
    monkeypatch.setattr(time, 'time', lambda: future)
    child = subprocess.Popen([sys.executable, '-c',
        "import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); "
        "print('locked',flush=True); time.sleep(float(sys.argv[2])); c.rollback(); c.close()",
        route.safety_db_path, str(hold)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'locked'
        assert client.call('browser_validate', request_id='a' * 32) is None
        assert owner.session._lease_ack['lease_version'] == 2
        assert owner.session._stopped is None
        assert not client.closed
        with closing(sqlite3.connect(route.scheduler_db_path)) as db:
            assert db.execute('SELECT count(*) FROM route_lease_commands').fetchone()[0] == 1
    finally:
        child.wait(timeout=12)
        child.stdout.close()
    assert child.returncode == 0


def test_committed_reservation_unknown_reply_is_read_back_not_redebited(managed, monkeypatch):
    from tools import persistent_request_gate
    route, client, _ = managed
    original = persistent_request_gate._try_reserve_scopes
    calls = []
    def commit_then_unknown(*args, **kwargs):
        calls.append(kwargs['authority']['request_id'])
        original(*args, **kwargs)
        error = sqlite3.OperationalError('fixture unknown commit')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        error.reservation_step = 'commit'
        error.reservation_rolled_back = False
        raise error
    monkeypatch.setattr(persistent_request_gate, '_try_reserve_scopes', commit_then_unknown)
    result = client.call('reserve', MEDIA, request_id=REQUEST_ID)
    assert result['delay'] == 0
    assert calls == [REQUEST_ID]
    assert_accounting(route, granted=True)


def test_confirmed_retry_deadline_is_tightened_by_health_and_media(pinned):
    from types import SimpleNamespace
    route, _, owner = pinned
    owner.execution_health = SimpleNamespace(check=lambda: None, deadline=time.monotonic()+12)
    deadline = owner._recovery_deadline({'operation': 'browser_validate', 'payload': {}})
    assert time.time()+10 < deadline <= time.time()+12
    owner.media_grants['media'] = dict(tokens={'s':'t'}, consumed=True, released=False, expires_at=time.time()+7)
    deadline = owner._recovery_deadline({'operation':'renew_request', 'payload':{'scope_tokens':{'s':'t'}}})
    assert time.time()+5 < deadline <= time.time()+7
    owner.execution_health = SimpleNamespace(check=lambda: (_ for _ in ()).throw(RuntimeError('lost')), deadline=time.monotonic()+50)
    with pytest.raises(RuntimeError, match='lost'):
        owner._recovery_deadline({'operation':'browser_validate','payload':{}})


@pytest.mark.parametrize('committed', [True, False])
def test_unknown_route_renewal_reads_exact_command_without_replay(tmp_path, monkeypatch, committed):
    from contextlib import contextmanager
    from backend.audit_agent.crawler_route import RouteOperation, RouteOperationStore, route_contract
    route_contract()
    from tools import persistent_request_gate
    now = time.time()
    store = RouteOperationStore(tmp_path/'route.sqlite3')
    operation = RouteOperation.create(owner_id='owner', account_id='account', profile_key='profile',
        route_mode='proxy_required', proxy_id='proxy', expires_at=now+300,
        proxy_expires_at=now+1200, context_id='context', snapshot_digest='a'*64)
    store.issue(operation)
    store.ack(operation.operation_id, owner_id='owner', lease_version=1,
              snapshot_digest=operation.snapshot_digest, context_id='context')
    original = persistent_request_gate.reservation_transaction
    calls = []
    @contextmanager
    def uncertain(connection, fence):
        calls.append(True)
        if committed:
            with original(connection, fence) as db:
                yield db
        else:
            try:
                connection.execute('BEGIN IMMEDIATE')
                yield connection
                connection.rollback()
            finally:
                connection.close()
        error = sqlite3.OperationalError('fixture unknown')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        error.reservation_step = 'commit'
        error.reservation_rolled_back = False
        raise error
    monkeypatch.setattr(persistent_request_gate, 'reservation_transaction', uncertain)
    def renew():
        return store.renew('exact-command', route_operation_id=operation.operation_id,
                           owner_id='owner', lease_version=1, authority_retry=True)
    if committed:
        assert renew()['lease_version'] == 2
    else:
        with pytest.raises(sqlite3.OperationalError):
            renew()
    assert len(calls) == 1
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute('SELECT count(*) FROM route_lease_commands').fetchone()[0] == int(committed)


@pytest.mark.parametrize('failure', ['deadline', 'revoked'])
def test_captured_execution_health_stops_owner_thread_before_authority_work(request, monkeypatch, failure):
    from backend.investigation_creation import execution_health
    from backend.investigation_creation.errors import LeaseLostError
    from types import SimpleNamespace
    state = {'revoked': False}
    health = SimpleNamespace(deadline=time.monotonic()+30)
    def check():
        if state['revoked'] or time.monotonic() >= health.deadline:
            raise LeaseLostError('fixture execution stopped')
    health.check = check
    health.checkpoint_once = lambda timeout=.2: check()
    with execution_health.health_context(health):
        route, client, owner = request.getfixturevalue('pinned')
    assert owner.execution_health is health
    assert execution_health.current_health() is None
    assert client.call('check_stop') is not None
    grant = client.call('reserve', {'operation': 'media', 'lease_seconds': 90})
    client.call('consume', {'grant': grant['grant']})
    if failure == 'deadline':
        health.deadline = time.monotonic()-1
    else:
        state['revoked'] = True
    monkeypatch.setattr(owner.session, 'check_stop', lambda: pytest.fail('lost execution reached route work'))
    from tools.collection_route import CollectionRouteError
    with pytest.raises(CollectionRouteError, match='PROXY_UNAVAILABLE'):
        client.call('check_stop')
    assert client.call('release', {'scope_tokens': grant['scope_tokens']}) is None


def test_route_bundle_carries_health_into_background_authority(pinned, monkeypatch):
    from backend.audit_agent import crawler_child_runtime, crawler_route
    from backend.investigation_creation import execution_health
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    route, _, existing = pinned
    health = SimpleNamespace(check=lambda: None, deadline=time.monotonic()+30)
    # Use the actual authority builder on a background thread lacking ContextVar.
    bundle = SimpleNamespace(snapshot=route, account_id=route.account_id,
        owner_id=route.owner_id, execution_id='thread-boundary', execution_health=health,
        account_store=SimpleNamespace(get=lambda _: {'profile_engine':'camoufox','profile_generation':1}))
    monkeypatch.setattr(crawler_route, 'probe_env', lambda _: {})
    monkeypatch.setattr(crawler_route, 'parent_account_policy', lambda _: {'min_interval':0,'per_minute':30})
    seen = []
    original = crawler_child_runtime.authority_for
    def build():
        assert execution_health.current_health() is None
        owner = original(bundle)
        seen.append(owner.execution_health)
        owner.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(build).result(3)
    assert seen == [health]


@pytest.mark.parametrize('operation', ['reserve', 'browser_validate'])
def test_real_claim_replacement_stops_authority_before_next_heartbeat(request, monkeypatch, tmp_path, operation):
    from datetime import datetime, timezone
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.worker import _LeaseHeartbeat
    from backend.investigation_creation.errors import LeaseLostError
    store = InvestigationCreationStore.__new__(InvestigationCreationStore)
    store.db_path = tmp_path/'real-claim.sqlite3'
    store.clock = lambda: datetime.now(timezone.utc)
    with sqlite3.connect(store.db_path) as db:
        db.executescript("CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT,heartbeat_at TEXT,updated_at TEXT);"
                         "INSERT INTO investigation_runs VALUES('run','claim','RUNNING','','');")
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    with pytest.raises(LeaseLostError):
        with lease:
            route, client, owner = request.getfixturevalue('pinned')
            assert owner.execution_health is lease
            assert client.call('browser_validate') is None
            with sqlite3.connect(store.db_path) as db:
                db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id='run'")
            assert not lease._lost.is_set() and lease._thread.is_alive()
            before = time.monotonic()
            monkeypatch.setattr(owner, '_execute', lambda *args: pytest.fail('replaced claim reached authority work'))
            from tools.collection_route import CollectionRouteError
            with pytest.raises(CollectionRouteError, match='PROXY_UNAVAILABLE'):
                client.call(operation, {'operation':'media','lease_seconds':90} if operation=='reserve' else None)
            assert time.monotonic()-before < 2
            assert lease._lost.is_set()
            with closing(sqlite3.connect(route.scheduler_db_path)) as db:
                assert db.execute('SELECT count(*) FROM request_scheduler_leases').fetchone()[0] == 0


@pytest.mark.parametrize('replace_claim', [False, True])
def test_busy_claim_read_recovers_or_observes_replacement(request, tmp_path, replace_claim):
    from datetime import datetime, timezone
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.worker import _LeaseHeartbeat
    from backend.investigation_creation.errors import LeaseLostError
    from contextlib import nullcontext
    import threading
    store = InvestigationCreationStore.__new__(InvestigationCreationStore)
    store.db_path = tmp_path/'read-claim.sqlite3'
    store.clock = lambda: datetime.now(timezone.utc)
    with sqlite3.connect(store.db_path) as db:
        db.executescript("CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT,heartbeat_at TEXT,updated_at TEXT);"
                         "INSERT INTO investigation_runs VALUES('run','claim','RUNNING','','');")
    with pytest.raises(LeaseLostError) if replace_claim else nullcontext():
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
            _, client, owner = request.getfixturevalue('pinned')
            locked = threading.Event()
            errors = []
            def writer():
                try:
                    with closing(sqlite3.connect(store.db_path)) as db:
                        db.execute('BEGIN EXCLUSIVE')
                        if replace_claim:
                            db.execute("UPDATE investigation_runs SET claim_token='replacement'")
                        locked.set()
                        time.sleep(1.2)
                        db.commit()
                except BaseException as exc:
                    errors.append(exc)
            thread = threading.Thread(target=writer)
            thread.start()
            assert locked.wait(2)
            try:
                if replace_claim:
                    from tools.collection_route import CollectionRouteError
                    with pytest.raises(CollectionRouteError, match='PROXY_UNAVAILABLE'):
                        client.call('browser_validate')
                    assert lease._lost.is_set()
                else:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        results = list(pool.map(lambda _: client.call('browser_validate'), range(8)))
                    assert results == [None] * 8
                    assert not lease._lost.is_set() and not client.closed
            finally:
                thread.join(3)
            assert not thread.is_alive() and not errors


@pytest.mark.parametrize('operation', ['initialize', 'authorize_pinned_context'])
def test_preoperation_claim_busy_recovers_new_authority_entrypoints(pinned, tmp_path, operation):
    from datetime import datetime, timezone
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.worker import _LeaseHeartbeat
    from backend.audit_agent.crawler_request_authority import RequestAuthority
    from tools.request_authority import AuthorityClient, ENV_FD
    import os
    import threading
    route, _, original_owner = pinned
    store = InvestigationCreationStore.__new__(InvestigationCreationStore)
    store.db_path = tmp_path/'entry-claim.sqlite3'
    store.clock = lambda: datetime.now(timezone.utc)
    with sqlite3.connect(store.db_path) as db:
        db.executescript("CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT,heartbeat_at TEXT,updated_at TEXT);"
                         "INSERT INTO investigation_runs VALUES('run','claim','RUNNING','','');")
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        from backend.audit_agent.config import settings
        owner = RequestAuthority(route, crawler_root=settings.media_crawler_dir,
            session_options={**original_owner.options, 'initial_ack':original_owner.initial_ack,
                             'execution_health':lease})
        env = dict(owner.env)
        env[ENV_FD] = str(os.dup(int(env[ENV_FD])))
        owner.bind_child(os.getpid())
        client = AuthorityClient(route, env=env)
        try:
            if operation != 'initialize':
                client.call('initialize')
            locked = threading.Event()
            failures = []
            def write():
                try:
                    with closing(sqlite3.connect(store.db_path)) as db:
                        db.execute('BEGIN EXCLUSIVE')
                        locked.set()
                        time.sleep(6)
                        db.rollback()
                except BaseException as exc:
                    failures.append(exc)
            thread = threading.Thread(target=write)
            thread.start()
            assert locked.wait(2)
            try:
                result = client.call(operation)
                assert result is not None
                assert not client.closed and not lease._lost.is_set()
                if operation == 'authorize_pinned_context':
                    assert owner.session.pinned_context_active
            finally:
                thread.join(8)
            assert not thread.is_alive() and not failures
        finally:
            client.close()
            owner.close()
