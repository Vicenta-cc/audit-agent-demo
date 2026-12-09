import gc
import weakref

import pytest

from backend.task_admission import resources


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(resources.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(resources.settings, 'crawler_camoufox_state_root', tmp_path / 'browsers')
    monkeypatch.setattr(resources.settings, 'request_scheduler_db', tmp_path / 'routes.db')
    monkeypatch.setattr(resources, '_check_fresh_account', lambda *args, **kwargs: True)


def test_failed_drain_survives_gc(isolated):
    bundle = resources.ExecutionLeaseBundle('job', 'owner', 'account')
    assert bundle.acquire()
    failing = [True]
    def drain():
        if failing[0]:
            raise RuntimeError('drain failed')
    bundle.add_closer(drain)
    ref = weakref.ref(bundle)
    with pytest.raises(RuntimeError):
        bundle.close()
    del bundle
    gc.collect()
    assert ref() is not None
    assert resources.acquire_account_handle('dy', 'account') is None
    failing[0] = False
    ref().close()
    gc.collect()
    assert ref() is None
    handle = resources.acquire_account_handle('dy', 'account')
    assert handle is not None
    handle.close()


def test_last_borrower_failure_retains_owner(isolated):
    bundle = resources.ExecutionLeaseBundle('job', 'owner', 'account')
    assert bundle.acquire()
    def fail():
        raise RuntimeError('drain')
    bundle.add_closer(fail)
    with pytest.raises(RuntimeError):
        with bundle.borrow():
            bundle.close()
    assert resources.acquire_account_handle('dy', 'account') is None
    bundle._closers.clear()
    bundle.close()


def test_new_claim_rejected_but_reentry_allowed(isolated, monkeypatch):
    with resources.account_lease('dy', 'account') as acquired:
        assert acquired
        monkeypatch.setattr(resources, '_check_fresh_account', lambda *args, **kwargs: False)
        with resources.account_lease('dy', 'account') as again:
            assert again
    with resources.account_lease('dy', 'account') as acquired:
        assert not acquired
    assert resources.acquire_account_handle('dy', 'account') is None


def test_unfinished_operation_blocks_even_without_browser(tmp_path, monkeypatch):
    import sqlite3
    from backend.audit_agent import crawler_route as routes
    path = tmp_path / 'routes.db'
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', path)
    monkeypatch.setattr(routes, 'assert_profile_browser_stopped', lambda account: None)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE route_operations(account_id TEXT, state TEXT)')
        db.execute("INSERT INTO route_operations VALUES ('a','issued')")
    with pytest.raises(routes.CollectionRouteError):
        routes.assert_fresh_account_stopped('a')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT state FROM route_operations').fetchone()[0] == 'issued'
        db.execute("UPDATE route_operations SET state='ended'")
    routes.assert_fresh_account_stopped('a')


def test_profile_failure_and_unreadable_ledger_fail_closed(tmp_path, monkeypatch):
    from backend.audit_agent import crawler_route as routes
    path = tmp_path / 'routes.db'
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', path)
    def active(account):
        raise routes.CollectionRouteError('PROXY_BUSY')
    monkeypatch.setattr(routes, 'assert_profile_browser_stopped', active)
    with pytest.raises(routes.CollectionRouteError):
        routes.assert_fresh_account_stopped('a')
    path.write_bytes(b'not a database')
    monkeypatch.setattr(routes, 'assert_profile_browser_stopped', lambda account: None)
    import sqlite3
    with pytest.raises(sqlite3.DatabaseError):
        routes.assert_fresh_account_stopped('a')


def test_live_unfinished_group_blocks_recovery(tmp_path, monkeypatch):
    import sqlite3
    import subprocess
    import sys
    from backend.audit_agent import crawler_route as routes
    path = tmp_path / 'routes.db'
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', path)
    monkeypatch.setattr(routes.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(routes.settings, 'crawler_camoufox_state_root', tmp_path / 'browser')
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE route_operations(account_id TEXT, state TEXT, child_pgid INTEGER)')
            db.execute("INSERT INTO route_operations VALUES ('a','draining',?)", (child.pid,))
        with pytest.raises(routes.CollectionRouteError):
            routes.assert_fresh_account_stopped('a')
        assert resources.acquire_account_handle('dy', 'a', recover_stopped=True) is None
    finally:
        child.terminate()
        child.wait(timeout=5)
    routes.assert_fresh_account_stopped('a', recover_stopped=True)


def test_browser_profile_owner_survives_launcher(tmp_path, monkeypatch):
    import socket
    import subprocess
    import sys
    from backend.audit_agent import crawler_route as routes
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', tmp_path / 'routes.db')
    monkeypatch.setattr(routes.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(routes.settings, 'crawler_camoufox_state_root', tmp_path / 'browser')
    directory = tmp_path / 'profiles' / resources.digest('dy:a')
    directory.mkdir(parents=True)
    browser = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        (directory / 'SingletonLock').symlink_to(f'{socket.gethostname()}-{browser.pid}')
        with resources.account_lease('dy', 'a') as acquired:
            assert not acquired
        assert resources.acquire_account_handle('dy', 'a') is None
    finally:
        browser.terminate()
        browser.wait(timeout=5)
    handle = resources.acquire_account_handle('dy', 'a')
    assert handle is not None
    handle.close()


@pytest.mark.parametrize('registered', [True, False])
def test_recover_stopped_requires_complete_stopped_evidence(tmp_path, monkeypatch, registered):
    import sqlite3
    import subprocess
    import sys
    from backend.audit_agent import crawler_route as routes
    path = tmp_path / 'routes.db'
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', path)
    monkeypatch.setattr(routes.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(routes.settings, 'crawler_camoufox_state_root', tmp_path / 'browser')
    old = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
    old.wait(timeout=5)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE route_operations(account_id TEXT, state TEXT, child_pgid INTEGER)')
        db.execute("INSERT INTO route_operations VALUES ('a','draining',?)", (old.pid if registered else None,))
    assert resources.acquire_account_handle('dy', 'a') is None
    handle = resources.acquire_account_handle('dy', 'a', recover_stopped=True)
    if not registered:
        assert handle is None
        return
    assert handle is not None
    class Accounts:
        def release_admissions_for_stopped_account(self, account_id):
            assert account_id == 'a'
            return 1
    try:
        assert routes.reconcile_stopped_route_admissions(Accounts(), 'a', handle) == 1
    finally:
        handle.close()
    ordinary = resources.acquire_account_handle('dy', 'a')
    assert ordinary is not None
    ordinary.close()


def test_explicit_recovery_retries_retained_drain_only(isolated):
    import time
    bundle = resources.ExecutionLeaseBundle('job', 'owner', 'account')
    assert bundle.acquire()
    failing = [True]
    calls = []
    def drain():
        calls.append(True)
        if failing[0]:
            raise RuntimeError('drain failed')
    def poll():
        drain()
        return True
    bundle.add_closer(drain, retry=poll)
    ref = weakref.ref(bundle)
    with pytest.raises(RuntimeError):
        bundle.close()
    del bundle
    gc.collect()
    assert resources.acquire_account_handle('dy', 'account') is None
    assert calls
    assert resources.acquire_account_handle('dy', 'account', recover_stopped=True) is None
    assert ref() is not None
    failing[0] = False
    deadline = time.monotonic() + 5
    handle = None
    while handle is None and time.monotonic() < deadline:
        handle = resources.acquire_account_handle('dy', 'account', recover_stopped=True)
        time.sleep(.02)
    assert handle is not None
    handle.close()
    while ref() is not None and time.monotonic() < deadline:
        gc.collect()
        time.sleep(.02)
    assert ref() is None


def test_reconcile_itself_rejects_missing_launch_evidence(tmp_path, monkeypatch):
    import sqlite3
    from backend.audit_agent import crawler_route as routes
    path = tmp_path / 'routes.db'
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', path)
    monkeypatch.setattr(routes.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(routes.settings, 'crawler_camoufox_state_root', tmp_path / 'browser')
    handle = resources.acquire_account_handle('dy', 'a')
    assert handle is not None
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE route_operations(account_id TEXT, state TEXT, child_pgid INTEGER)')
        db.execute("INSERT INTO route_operations VALUES ('a','issued',NULL)")
    class Accounts:
        def release_admissions_for_stopped_account(self, account_id):
            pytest.fail('must not mutate admission without stopped evidence')
    try:
        with pytest.raises(routes.CollectionRouteError):
            routes.reconcile_stopped_route_admissions(Accounts(), 'a', handle)
        with sqlite3.connect(path) as db:
            assert db.execute('SELECT state FROM route_operations').fetchone()[0] == 'issued'
    finally:
        handle.close()


def test_recovery_never_signals_reused_process_group(monkeypatch):
    from types import SimpleNamespace
    from backend.audit_agent import crawler_route as routes
    import subprocess
    process = SimpleNamespace(pid=12345, poll=lambda: 0)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='12345 S\n'))
    monkeypatch.setattr(routes.os, 'killpg', lambda *args: pytest.fail('recovery must not signal'))
    marker = resources.stopped_recovery_only.set(True)
    try:
        with pytest.raises(routes.CollectionRouteError):
            routes._stop_probe_process_group(process)
        monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='42 S\n'))
        routes._stop_probe_process_group(process)
        monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='12345 S\n'))
        with pytest.raises(routes.CollectionRouteError):
            routes._stop_probe_process_group(process)  # A recycled PGID cannot reuse old stop proof.
    finally:
        resources.stopped_recovery_only.reset(marker)


def test_ended_historical_group_is_not_a_live_identity(tmp_path, monkeypatch):
    import sqlite3
    from backend.audit_agent import crawler_route as routes
    path = tmp_path / 'routes.db'
    monkeypatch.setattr(routes.settings, 'request_scheduler_db', path)
    monkeypatch.setattr(routes, 'assert_profile_browser_stopped', lambda account: None)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE route_operations(account_id TEXT,state TEXT,child_pgid INTEGER)')
        db.execute("INSERT INTO route_operations VALUES ('a','ended',12345)")
    routes.assert_fresh_account_stopped('a')


from test_crawler_login_v2_manager import manager, start  # Offline helper fixture.


def test_active_account_login_reaches_stopped_resource_recovery(manager, monkeypatch):
    m, account = manager
    assert account.get('route_state') not in {'manual_required', 'challenge_paused', 'recovery_check'}
    m.lease_factory = None
    monkeypatch.setattr(m.store, 'begin_manual_recovery', lambda *a, **k: pytest.fail('must not change platform risk recovery'))
    bundle = resources.ExecutionLeaseBundle('old-job', 'user', account['id'])
    assert bundle.acquire()
    failed = [True]
    def drain():
        if failed[0]:
            raise RuntimeError('offline drain')
    bundle.add_closer(drain, retry=lambda: (drain(), True)[1])
    with pytest.raises(RuntimeError):
        bundle.close()
    failed[0] = False
    ref = weakref.ref(bundle)
    del bundle
    gc.collect()
    import time
    deadline = time.monotonic() + 5
    while ref() is not None and time.monotonic() < deadline:
        resources._retry_failed_account_drains(account['id'])
        gc.collect()
        time.sleep(.02)
    assert ref() is None
    snapshot = start(m, account, 'active-resource-recovery')
    assert snapshot['operation_id']
    gc.collect()
    assert ref() is None


def test_readonly_recovery_does_not_close_live_asset_or_config_child(monkeypatch):
    from types import SimpleNamespace
    from backend.audit_agent import crawler_route as routes
    process = SimpleNamespace(pid=12345, poll=lambda: None,
        stdin=SimpleNamespace(write=lambda *a: pytest.fail('must not send close')))
    pipe = SimpleNamespace(drain=lambda: pytest.fail('must not drain active child'))
    config = routes.RouteConfigPipe.__new__(routes.RouteConfigPipe)
    config.process = process
    marker = resources.stopped_recovery_only.set(True)
    try:
        with pytest.raises(routes.CollectionRouteError):
            routes.close_asset_browser_child(process, pipe)
        with pytest.raises(routes.CollectionRouteError):
            config.close()
    finally:
        resources.stopped_recovery_only.reset(marker)
