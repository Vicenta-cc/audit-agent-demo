"""Pending owner cleanup must not starve other accounts' real authority channels.

Network/bootstrap/browser rendering are offline fixtures. The private FD, parent
Route renewal, shared request lease ledger, and execution heartbeat are real.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from backend.audit_agent.config import settings
from backend.investigation_creation.store import InvestigationCreationStore
from backend.investigation_creation.worker import _LeaseHeartbeat
from backend.task_admission import resources
from tests.test_camoufox_direct_route import direct  # noqa: F401
from tests.test_crawler_authority_browser_busy import pinned  # noqa: F401
from tests.test_crawler_authority_database_busy import recovering_call, retry_seen  # noqa: F401
from tests.test_crawler_request_renewal import real_worker  # noqa: F401


@contextmanager
def pending_cleanup():
    stopped = threading.Event()
    polling = threading.Event()
    calls = []
    bundle = resources.ExecutionLeaseBundle('cleanup-job', 'cleanup-owner', 'cleanup-account')
    assert bundle.acquire()

    def close():
        calls.append('close')
        if not stopped.is_set():
            raise RuntimeError('offline resource has not stopped')

    def poll():
        polling.set()
        return stopped.is_set()

    bundle.add_closer(close, retry=poll)
    with pytest.raises(RuntimeError, match='has not stopped'):
        bundle.close()
    assert polling.wait(3)
    try:
        assert resources.acquire_account_handle('dy', 'cleanup-account') is None
        yield stopped
        assert calls == ['close']
        assert resources.acquire_account_handle('dy', 'cleanup-account') is None
    finally:
        stopped.set()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            handle = resources.acquire_account_handle('dy', 'cleanup-account')
            if handle is not None:
                handle.close()
                break
            time.sleep(.02)
        else:
            pytest.fail('stopped account did not recover through its original owner')
        assert calls == ['close']


@contextmanager
def heartbeat(root):
    path = root / 'execution-heartbeat.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT,
                heartbeat_at TEXT,updated_at TEXT);
            CREATE TABLE ticks(id INTEGER PRIMARY KEY);
            CREATE TRIGGER tick AFTER UPDATE ON investigation_runs BEGIN
                INSERT INTO ticks(id) VALUES(NULL);
            END;
            INSERT INTO investigation_runs VALUES('running','token','RUNNING','','');
        """)
    store = InvestigationCreationStore.__new__(InvestigationCreationStore)
    store.db_path = path
    store.clock = lambda: datetime.now(timezone.utc)

    def ticks():
        with sqlite3.connect(path) as db:
            return db.execute('SELECT count(*) FROM ticks').fetchone()[0]

    with _LeaseHeartbeat(store, 'running', 'token', interval_seconds=.05) as lease:
        yield ticks
        lease.assert_owned()


def wait_for_heartbeat(ticks, before):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if ticks() >= before + 2:
            return
        time.sleep(.01)
    pytest.fail('other execution heartbeat stopped progressing during cleanup')


@contextmanager
def independent_writer(path):
    code = """import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as db:
 db.execute('BEGIN IMMEDIATE')
 print('locked',flush=True)
 sys.stdin.readline()
 db.rollback()
"""
    writer = subprocess.Popen([sys.executable, '-c', code, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        import selectors
        with selectors.DefaultSelector() as selector:
            selector.register(writer.stdout, selectors.EVENT_READ)
            assert selector.select(5), 'independent writer did not acquire SQLite'
        assert writer.stdout.readline().strip() == 'locked'
        yield
    finally:
        output, error = writer.communicate('release\n', timeout=5)
        assert writer.returncode == 0, error


def accounting(route):
    with sqlite3.connect(route.scheduler_db_path) as db:
        return db.execute('SELECT platform,request_times_json,next_allowed_at,cooldown_until '
                          'FROM request_scheduler_state ORDER BY platform').fetchall()


def test_pending_cleanup_allows_pinned_authority_route_and_media_renewal(
        pinned, retry_seen, tmp_path, monkeypatch):
    route, client, owner = pinned
    identity = (route.account_id, route.observed_exit_ip, route.exit_generation, route.context_id)
    with pending_cleanup(), heartbeat(tmp_path) as ticks:
        # Cross the existing renewal threshold without shortening or extending policy TTL.
        now = time.time() + 275
        monkeypatch.setattr(time, 'time', lambda: now)
        assert client.call('browser_validate') is None
        assert owner.session._lease_ack['lease_version'] == 2
        with sqlite3.connect(route.scheduler_db_path) as db:
            assert db.execute('SELECT count(*) FROM route_lease_commands').fetchone()[0] == 1
        snapshot = owner.session.snapshot
        assert (snapshot.account_id, snapshot.observed_exit_ip,
                snapshot.exit_generation, snapshot.context_id) == identity
        assert snapshot.local_direct_pinned

        # A different OS process contends with the real safety database. The
        # unchanged private authority performs bounded busy recovery afterwards.
        before = ticks()
        with independent_writer(route.safety_db_path):
            pending = recovering_call(client, 'browser_validate')
            assert retry_seen.wait(3)
            wait_for_heartbeat(ticks, before)
            assert not pending.done()
        assert pending.result(4) is None
        assert not client.closed

        grant = client.call('reserve', {'operation': 'media', 'lease_seconds': 90})
        assert grant['delay'] == 0
        assert client.call('consume', {'grant': grant['grant']}) is None
        charged = accounting(route)
        renewed = client.call('renew_request', {'scope_tokens': grant['scope_tokens']})
        assert renewed['expires_at'] > time.time()
        assert accounting(route) == charged
        with sqlite3.connect(route.scheduler_db_path) as db:
            assert db.execute('SELECT consumed FROM crawler_authority_ledger WHERE grant=?',
                              (grant['grant'],)).fetchone() == (1,)
            for scope, token in grant['scope_tokens'].items():
                assert db.execute('SELECT platform,expires_at FROM request_scheduler_leases WHERE token=?',
                                  (token,)).fetchone() == (scope, renewed['expires_at'])
        assert client.call('release', {'scope_tokens': grant['scope_tokens']}) is None


def test_pending_cleanup_allows_independent_child_media_renewal_and_heartbeat(
        tmp_path, monkeypatch, request):
    # Configure resource identity before the child fixture. Its authority setup
    # is offline and its child explicitly forbids sqlite3.connect.
    monkeypatch.setattr(settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(settings, 'crawler_camoufox_state_root', tmp_path / 'browsers')
    monkeypatch.setattr(settings, 'request_scheduler_db', tmp_path / 'route-ledger.sqlite3')
    monkeypatch.setattr(settings, 'task_resource_lock_dir', tmp_path / 'locks')
    handle, child, tokens, call = request.getfixturevalue('real_worker')
    with pending_cleanup(), heartbeat(tmp_path) as ticks:
        before = ticks()
        first = call('renew_request', 'e' * 32)
        assert first['ok'] and first['result']['expires_at'] > time.time()
        assert call('renew_request', 'e' * 32) == first
        wait_for_heartbeat(ticks, before)
        assert child.poll() is None
        with sqlite3.connect(handle.snapshot.scheduler_db_path) as db:
            rows = db.execute('SELECT platform,token,pid FROM request_scheduler_leases').fetchall()
            assert {scope: token for scope, token, _ in rows} == tokens
            assert {pid for _, _, pid in rows} == {child.pid}
            assert all(len(json.loads(row[0])) == 1 for row in
                       db.execute('SELECT request_times_json FROM request_scheduler_state'))
        assert call('release')['ok']
        assert not call('renew_request')['ok']
