"""Owner-local cleanup across real processes; no platform or browser requests.

The API process uses the real login lease boundary, without starting HTTP/login.
The renewal probe uses the real RouteOperationStore, not the browser authority.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import selectors
import socket
import sqlite3
import subprocess
import sys
import time

import pytest

from backend.audit_agent.config import settings
from backend.task_admission import resources


def _configure(root):
    settings.crawler_browser_profile_root = root / 'profiles'
    settings.crawler_camoufox_state_root = root / 'browsers'
    settings.request_scheduler_db = root / 'routes.sqlite3'
    settings.task_resource_lock_dir = root / 'locks'


def _say(value):
    print(json.dumps(value), flush=True)


def _owner(root):
    """A persistent Worker surrogate owns real locks and a real child process."""
    bundle = resources.ExecutionLeaseBundle('offline-job', 'offline-owner', 'account')
    assert bundle.acquire()
    child = subprocess.Popen(
        [sys.executable, '-c', 'import sys; sys.stdin.read()'],
        stdin=subprocess.PIPE, pass_fds=bundle.pass_fds, start_new_session=True,
    )
    calls = {'close': 0, 'poll': 0}

    def close():
        calls['close'] += 1
        if child.poll() is None:
            raise RuntimeError('resource is still running')

    def retry():
        calls['poll'] += 1
        return child.poll() is not None

    bundle.add_closer(close, retry=retry)
    borrow = bundle.borrow()
    borrow.__enter__()
    bundle.close()

    def status():
        handle = resources.acquire_account_handle('dy', 'account')
        available = handle is not None
        if handle is not None:
            handle.close()
        return dict(available=available, child_alive=child.poll() is None, **calls)

    _say(status())
    try:
        for command in sys.stdin:
            command = command.strip()
            if command == 'return-borrower':
                try:
                    borrow.__exit__(None, None, None)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('the first close must fail with a live child')
                borrow = None
            elif command == 'stop-child':
                child.communicate(b'', timeout=5)
            elif command == 'status':
                pass
            elif command == 'exit':
                break
            else:
                raise AssertionError(command)
            _say(status())
    finally:
        if child.poll() is None:
            child.communicate(b'', timeout=5)
        if borrow is not None:
            borrow.__exit__(None, None, None)
        # Teardown only: the tests already proved automatic recovery before exit.
        bundle.close()


def _claim(root, mode):
    if mode == 'api':
        from backend.audit_agent.crawler_login_v2_manager import CrawlerLoginV2Manager, LoginV2Error
        manager = object.__new__(CrawlerLoginV2Manager)
        manager.lease_factory = None
        from backend.audit_agent.crawler_account_store import crawler_account_store
        manager.store = crawler_account_store
        try:
            handles = manager._leases('account', recover_stopped=True)
        except LoginV2Error as error:
            _say(dict(acquired=False, code=error.code, local_retained=len(resources._failed_drains)))
        else:
            for handle in handles:
                handle.close()
            _say(dict(acquired=True, local_retained=len(resources._failed_drains)))
    else:
        handle = resources.acquire_account_handle('dy', 'account')
        _say(dict(acquired=handle is not None))
        if handle is not None:
            handle.close()


def _progress(root):
    """Other-account work, real execution heartbeat, and durable Route renewal."""
    from backend.audit_agent.crawler_route import RouteOperation, RouteOperationStore
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.worker import _LeaseHeartbeat

    heartbeat_path = root / 'heartbeat.sqlite3'
    with sqlite3.connect(heartbeat_path) as db:
        db.executescript("""
            CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT,
                heartbeat_at TEXT,updated_at TEXT);
            CREATE TABLE ticks(id INTEGER PRIMARY KEY);
            CREATE TRIGGER tick AFTER UPDATE ON investigation_runs BEGIN
                INSERT INTO ticks(id) VALUES(NULL);
            END;
            INSERT INTO investigation_runs VALUES('other','token','RUNNING','','');
        """)
    store = InvestigationCreationStore.__new__(InvestigationCreationStore)
    store.db_path = heartbeat_path
    store.clock = lambda: datetime.now(timezone.utc)
    routes = RouteOperationStore(str(root / 'other-routes.sqlite3'))
    op = RouteOperation(operation_id='other-route', lease_id='other-lease', lease_version=1,
        owner_id='other-owner', account_id='other-account', profile_key='other-profile',
        route_mode='legacy_direct', expires_at=time.time() + 120,
        context_id='other-context', snapshot_digest='a' * 64)
    routes.issue(op)
    routes.ack(op.operation_id, owner_id=op.owner_id, lease_version=1,
               snapshot_digest=op.snapshot_digest, context_id=op.context_id)
    account = resources.acquire_account_handle('dy', 'other-account')
    assert account is not None
    try:
        with _LeaseHeartbeat(store, 'other', 'token', interval_seconds=.05) as lease:
            version = 1
            for i in range(4):
                ticket = routes.renew(f'other-renew-{i}', route_operation_id=op.operation_id,
                    owner_id=op.owner_id, lease_version=version)
                version = ticket['lease_version']
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with sqlite3.connect(heartbeat_path) as db:
                    ticks = db.execute('SELECT count(*) FROM ticks').fetchone()[0]
                if ticks >= 3:
                    break
                time.sleep(.01)
            lease.assert_owned()
            assert ticks >= 3
            _say(dict(account_acquired=True, route_version=version, heartbeat_ticks=ticks))
    finally:
        account.close()


_BOOTSTRAP = """import os,runpy,sys
import dotenv
dotenv.load_dotenv=lambda *a,**k:False
script=sys.argv[1]
sys.argv=sys.argv[1:]
runpy.run_path(script,run_name='__main__')
"""


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for name, suffix in (
        ('crawler_browser_profile_root', 'profiles'), ('crawler_camoufox_state_root', 'browsers'),
        ('request_scheduler_db', 'routes.sqlite3'), ('task_resource_lock_dir', 'locks'),
    ):
        monkeypatch.setattr(settings, name, tmp_path / suffix)
    return tmp_path


def _spawn(root, mode, *extra):
    env = dict(os.environ)
    for name, suffix in (
        ('XHS_AUDIT_DATA_DIR', 'data'), ('XHS_AUDIT_OUTPUTS_DIR', 'outputs'),
        ('HERMES_HOME', 'hermes'), ('APP_AUTH_DB', 'auth.sqlite3'),
    ):
        env[name] = str(root / suffix)
    env.update(APP_AUTH_MODE='disabled', APP_AUTH_COOKIE_SECURE='false')
    env.pop('CAMOUFOX_RELEASE_MANIFEST', None)
    app = Path(__file__).resolve().parents[1]
    # Preserve the offline runner's sitecustomize network guard in child processes.
    env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(app), env.get('PYTHONPATH', ''))))
    return subprocess.Popen([sys.executable, '-c', _BOOTSTRAP, str(Path(__file__).resolve()),
                             mode, str(root), *extra], cwd=app, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _read(process, timeout=10):
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        assert selector.select(timeout), 'offline process did not reply'
    line = process.stdout.readline()
    if not line:
        _, error = process.communicate(timeout=3)
        pytest.fail(f'offline process exited {process.returncode}: {error}')
    return json.loads(line)


def _command(process, command):
    process.stdin.write(command + '\n')
    process.stdin.flush()
    return _read(process)


def _once(root, mode):
    process = _spawn(root, mode)
    output, error = process.communicate(timeout=12)
    assert process.returncode == 0, error
    return json.loads(output)


@contextmanager
def _running_owner(root):
    process = _spawn(root, 'owner')
    try:
        first = _read(process)
        assert not first['available'] and first['child_alive'] and first['close'] == 0
        yield process
    finally:
        if process.poll() is None:
            output, error = process.communicate('exit\n', timeout=12)
            assert process.returncode == 0, error


def _wait_available(owner):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        state = _command(owner, 'status')
        if state['available']:
            return state
        time.sleep(.05)
    pytest.fail('original owner did not automatically finish stopped-resource cleanup')


def test_owner_automatically_recovers_after_child_stops_without_api_access(isolated):
    with _running_owner(isolated) as owner:
        # A real API process has its own empty registry and cannot touch the owner's FD.
        api = _once(isolated, 'api')
        assert api == dict(acquired=False, code='ACCOUNT_BUSY', local_retained=0)
        assert not _once(isolated, 'contender')['acquired']
        failed = _command(owner, 'return-borrower')
        assert failed['close'] == 1 and failed['child_alive'] and not failed['available']
        assert not _once(isolated, 'api')['acquired']
        assert not _once(isolated, 'contender')['acquired']
        _command(owner, 'stop-child')
        recovered = _wait_available(owner)
        assert recovered['close'] == 1  # No re-submission of the real close operation.
        assert recovered['poll'] >= 1
        assert owner.poll() is None
        assert _once(isolated, 'api')['acquired']
        assert _once(isolated, 'contender')['acquired']


def test_pending_owner_cleanup_does_not_block_other_process_heartbeat_or_route_renewal(isolated):
    with _running_owner(isolated) as owner:
        _command(owner, 'return-borrower')
        progress = _once(isolated, 'progress')
        assert progress['account_acquired']
        assert progress['route_version'] == 5
        assert progress['heartbeat_ticks'] >= 3
        pending = _command(owner, 'status')
        assert pending['child_alive'] and not pending['available'] and pending['close'] == 1
        _command(owner, 'stop-child')
        _wait_available(owner)


@pytest.mark.parametrize('kind', ['missing_pgid', 'live_pgid', 'unknown_profile', 'live_profile'])
def test_owner_exit_retains_unknown_or_live_resource_boundary(isolated, kind):
    child = subprocess.Popen([sys.executable, '-c', 'import sys;sys.stdin.read()'],
                             stdin=subprocess.PIPE, start_new_session=True)
    prior_owner = None
    try:
        # Another process persists the unfinished operation while holding the account FD,
        # then is killed. A newly available flock is not by itself a stop proof.
        code = """import fcntl,sqlite3,sys
from pathlib import Path
p=Path(sys.argv[1]);p.parent.mkdir(parents=True,exist_ok=True)
h=p.open('a+b');fcntl.flock(h,fcntl.LOCK_EX)
with sqlite3.connect(sys.argv[2]) as d:
 d.execute('CREATE TABLE route_operations(account_id TEXT,state TEXT,child_pgid INTEGER)')
 d.execute("INSERT INTO route_operations VALUES('account',?,?)",(sys.argv[3],None if sys.argv[4]=='none' else int(sys.argv[4])))
print('persisted',flush=True)
sys.stdin.read()
"""
        state = 'ended' if 'profile' in kind else 'draining'
        prior_owner = subprocess.Popen([sys.executable, '-c', code,
            str(resources.account_lock_path('dy', 'account')), str(isolated/'routes.sqlite3'),
            state, 'none' if kind == 'missing_pgid' else str(child.pid)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        with selectors.DefaultSelector() as selector:
            selector.register(prior_owner.stdout, selectors.EVENT_READ)
            assert selector.select(5), 'old owner did not persist its resource record'
        assert prior_owner.stdout.readline().strip() == 'persisted'
        prior_owner.kill()
        prior_owner.communicate(timeout=5)
        assert prior_owner.returncode < 0
        if 'profile' in kind:
            profile = isolated / 'profiles' / resources.digest('dy:account')
            profile.mkdir(parents=True)
            target = 'unknown-owner' if kind == 'unknown_profile' else f'{socket.gethostname()}-{child.pid}'
            (profile / 'SingletonLock').symlink_to(target)
        assert not _once(isolated, 'api')['acquired']
        assert child.poll() is None
        with sqlite3.connect(isolated/'routes.sqlite3') as db:
            assert db.execute('SELECT state FROM route_operations').fetchone()[0] == state
        child.communicate(b'', timeout=5)
        if kind in {'missing_pgid', 'unknown_profile'}:
            assert not _once(isolated, 'api')['acquired']
        else:
            assert _once(isolated, 'api')['acquired']
    finally:
        if prior_owner is not None and prior_owner.poll() is None:
            prior_owner.kill()
            prior_owner.communicate(timeout=5)
        if child.poll() is None:
            child.communicate(b'', timeout=5)


if __name__ == '__main__':
    # runpy preserves the bootstrap script path as argv[0].
    mode, root = sys.argv[1], Path(sys.argv[2])
    _configure(root)
    if mode == 'owner':
        _owner(root)
    elif mode == 'progress':
        _progress(root)
    else:
        _claim(root, mode)
