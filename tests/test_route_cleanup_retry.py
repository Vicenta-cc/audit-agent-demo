"""Owner cleanup stays bounded and never mistakes timeout for a stopped resource."""
import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from backend.audit_agent import crawler_route as routes
from backend.audit_agent.crawler_account_store import CrawlerAccountStore


def eventually(check, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.01)
    raise AssertionError('cleanup did not complete')


def test_async_close_timeout_keeps_one_real_operation_and_live_loop(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    async def close():
        calls.append('close')
        entered.set()
        while not release.is_set():
            await asyncio.sleep(.01)

    helper = routes._AssetLoopSession(SimpleNamespace(snapshot=None), lazy=True)
    helper.context = SimpleNamespace(close=close)
    try:
        assert helper.poll_close() is False
        assert entered.wait(2)
        future = helper._close_future
        original_result = future.result

        def timeout(*args, **kwargs):
            if kwargs.get('timeout') == 310:
                raise FutureTimeout()
            return original_result(*args, **kwargs)

        monkeypatch.setattr(future, 'result', timeout)
        with pytest.raises(FutureTimeout):
            helper.close()
        for _ in range(20):
            assert helper.poll_close() is False
            assert helper._close_future is future
        assert helper.thread.is_alive() and calls == ['close']
        release.set()
        eventually(helper.poll_close)
        assert calls == ['close'] and not helper.thread.is_alive()
        assert helper.loop.is_closed()
    finally:
        release.set()
        eventually(helper.poll_close)


def test_borrowed_session_and_context_share_one_close_future():
    calls = []
    async def session_close():
        calls.append('session')
    async def context_close():
        calls.append('context')
    helper = routes._BorrowedChildSession(SimpleNamespace(snapshot=None), lazy=True)
    helper.session = SimpleNamespace(close=session_close)
    helper.context = SimpleNamespace(close=context_close)
    helper.close()
    assert helper.poll_close() is True
    helper.close()
    assert calls == ['session', 'context']


def test_receipt_join_timeout_keeps_descriptors_until_thread_exits():
    release = threading.Event()
    bundle = SimpleNamespace(snapshot=SimpleNamespace(), child_receipt='old')
    pipe = routes.RouteReceiptPipe(bundle)
    bundle.child_receipt_pipe = pipe
    pipe.thread = threading.Thread(target=lambda: release.wait(5))
    pipe.thread.start()
    try:
        with pytest.raises(routes.CollectionRouteError, match='PROXY_BUSY'):
            pipe.close()
        assert pipe.read_fd is not None and pipe.ack_write_fd is not None
        assert not pipe.poll_close()
        release.set()
        pipe.thread.join(2)
        assert pipe.poll_close()
        assert pipe.read_fd is None and pipe.ack_write_fd is None
    finally:
        release.set()
        pipe.thread.join(2)
        pipe.close()


def test_config_join_return_is_not_thread_exit(monkeypatch):
    pipe = routes.RouteConfigPipe(None)
    alive = [True]
    pipe.thread = SimpleNamespace(join=lambda **kwargs: None, is_alive=lambda: alive[0])
    with pytest.raises(routes.CollectionRouteError, match='PROXY_BUSY'):
        pipe.close()
    assert not pipe.poll_close()
    alive[0] = False
    assert pipe.poll_close()


def writer(path):
    child = subprocess.Popen([sys.executable, '-c',
        "import sqlite3,sys;d=sqlite3.connect(sys.argv[1]);d.execute('BEGIN IMMEDIATE');"
        "print('locked',flush=True);sys.stdin.readline();d.rollback();d.close()", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == 'locked'
    return child


def release_writer(child):
    child.communicate('release\n', timeout=3)
    assert child.returncode == 0


def test_route_ending_busy_is_bounded_and_retry_is_idempotent(tmp_path):
    store = routes.RouteOperationStore(str(tmp_path / 'routes.sqlite3'))
    operation = routes.RouteOperation(operation_id='operation', lease_id='lease', lease_version=1,
        owner_id='owner', account_id='account', profile_key='profile', route_mode='legacy_direct',
        expires_at=time.time() + 100, context_id='context', snapshot_digest='a' * 64)
    store.issue(operation)
    bundle = SimpleNamespace(route_operation_store=store, snapshot=operation)
    child = writer(store.db_path)
    try:
        start = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            routes.end_route_operation(bundle, cleanup_retry=True)
        assert time.monotonic() - start < .5
    finally:
        release_writer(child)
    routes.end_route_operation(bundle, cleanup_retry=True)
    routes.end_route_operation(bundle, cleanup_retry=True)
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute('SELECT state FROM route_operations').fetchone() == ('ended',)


@pytest.mark.parametrize('conflict', ['context', 'owner', 'child', 'ack'])
def test_unpublished_cleanup_refuses_conflicting_issue_evidence(tmp_path, conflict):
    from dataclasses import replace
    store = routes.RouteOperationStore(str(tmp_path / 'routes.sqlite3'))
    expected = routes.RouteOperation.create(owner_id='owner', account_id='account', profile_key='profile',
        route_mode='legacy_direct', expires_at=time.time() + 100, context_id='context', snapshot_digest='a' * 64)
    operation = {'context': replace(expected, context_id='different'),
                 'owner': replace(expected, owner_id='other')}.get(conflict, expected)
    store.issue(operation)
    if conflict == 'child':
        store.record_child(operation.operation_id, owner_id=operation.owner_id, lease_version=1, child_pgid=123)
    if conflict == 'ack':
        store.ack(operation.operation_id, owner_id=operation.owner_id, lease_version=1,
                  snapshot_digest=operation.snapshot_digest, context_id=operation.context_id)
    with closing(sqlite3.connect(store.db_path)) as db:
        before = db.execute('SELECT * FROM route_operations').fetchone()
        with pytest.raises(routes.CollectionRouteError, match='PROXY_BUSY'):
            store.end_unpublished(expected, cleanup_retry=True)
        assert db.execute('SELECT * FROM route_operations').fetchone() == before


def test_route_ending_does_not_wait_for_store_mutex(tmp_path):
    store = routes.RouteOperationStore(str(tmp_path / 'routes.sqlite3'))
    held, release = threading.Event(), threading.Event()
    def hold():
        with store._lock:
            held.set()
            release.wait(3)
    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(1)
    try:
        start = time.monotonic()
        with pytest.raises(routes.CollectionRouteError, match='PROXY_BUSY'):
            store.transition('operation', state='draining', owner_id='owner', lease_version=1,
                             cleanup_retry=True)
        assert time.monotonic() - start < .1
    finally:
        release.set()
        thread.join(2)


def test_admission_release_busy_then_unknown_result_replay_does_not_duplicate(tmp_path):
    path = tmp_path / 'accounts.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript('''CREATE TABLE crawler_route_admissions(
            account_id TEXT,operation_id TEXT,exit_key TEXT,state TEXT);
            CREATE TABLE crawler_route_events(account_id TEXT,event_type TEXT,
            operation_id TEXT,shared_exit_key TEXT,created_at REAL);
            INSERT INTO crawler_route_admissions VALUES('account','operation','exit','active');''')
    store = CrawlerAccountStore.__new__(CrawlerAccountStore)
    store.db_path = path
    child = writer(path)
    try:
        start = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            routes._poll_release_admission(store, 'operation')
        assert time.monotonic() - start < .5
    finally:
        release_writer(child)
    assert routes._poll_release_admission(store, 'operation')
    assert routes._poll_release_admission(store, 'operation')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT state FROM crawler_route_admissions').fetchone() == ('ended',)
        assert db.execute('SELECT count(*) FROM crawler_route_events').fetchone() == (1,)


def test_close_waits_for_pending_open_before_stopping_loop():
    opened, release = threading.Event(), threading.Event()
    calls = []
    helper = routes._AssetLoopSession(SimpleNamespace(snapshot=None), lazy=True)

    async def context_close():
        calls.append('closed')

    async def opening():
        async with helper._opening_lock:
            opened.set()
            while not release.is_set():
                await asyncio.sleep(.01)
            helper.context = SimpleNamespace(close=context_close)

    pending_open = asyncio.run_coroutine_threadsafe(opening(), helper.loop)
    assert opened.wait(2)
    try:
        assert helper.poll_close() is False
        time.sleep(.03)
        assert helper.poll_close() is False and helper.thread.is_alive()
        release.set()
        pending_open.result(timeout=2)
        eventually(helper.poll_close)
        assert calls == ['closed']
    finally:
        release.set()
        eventually(helper.poll_close)
