"""Transaction ownership evidence: real SQLite contention and uncertain outcomes."""
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from backend.investigation_creation import execution_health as module


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'target.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE records (value INTEGER)')
    return path


class Health:
    collection_wait_controller = None
    def __init__(self):
        self.deadline = time.monotonic() + 1
        self.checked = []
    def check(self):
        pass
    def checkpoint_once(self, *, timeout):
        self.checked.append(timeout)


def test_real_begin_busy_releases_mutex_before_retry(database):
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    mutex = threading.Lock()
    health = Health()
    def check():
        assert mutex.acquire(blocking=False), 'retry retained store mutex'
        mutex.release()
        blocker.rollback()
    health.check = check
    calls = []
    def write(db):
        calls.append(1)
        db.execute('INSERT INTO records VALUES (7)')
        return 7
    try:
        with module.health_context(health):
            assert module.run_sql_transaction(lambda: sqlite3.connect(database, timeout=0), write, lock=mutex) == 7
    finally:
        blocker.close()
    assert calls == [1] and health.checked == [0]
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT value FROM records').fetchall() == [(7,)]


def test_raw_commit_preserves_original_timeout_without_replay(database):
    """A reader may finish during the original raw COMMIT timeout."""
    ready, wrote = threading.Event(), threading.Event()
    errors, calls = [], []
    def reader():
        try:
            with sqlite3.connect(database) as db:
                db.execute('BEGIN')
                db.execute('SELECT * FROM records').fetchall()
                ready.set()
                assert wrote.wait(2)
                time.sleep(.05)
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=reader)
    thread.start()
    assert ready.wait(2)
    def write(db):
        calls.append(1)
        db.execute('INSERT INTO records VALUES (11)')
        wrote.set()
    try:
        with module.health_context(Health()):
            module.run_sql_transaction(lambda: sqlite3.connect(database, timeout=.2), write)
    finally:
        wrote.set()
        thread.join(2)
    assert not thread.is_alive() and not errors
    assert calls == [1]
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT value FROM records').fetchall() == [(11,)]


def test_job_connection_setup_failure_closes_connection(monkeypatch, database):
    from backend.audit_agent.job_store import JobStore
    closed = []
    class Connection:
        def execute(self, sql):
            raise sqlite3.OperationalError('setup failed')
        def close(self):
            closed.append(True)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: Connection())
    store = object.__new__(JobStore)
    store.db_path = database
    with pytest.raises(sqlite3.OperationalError, match='setup failed'):
        store._connect()
    assert closed == [True]


@pytest.mark.parametrize('failure', ['ack_lost', 'commit_busy', 'rollback_failed', 'close_failed'])
def test_unknown_commit_or_cleanup_never_replays(database, failure):
    calls = []
    class Connection(sqlite3.Connection):
        def commit(self):
            if failure == 'ack_lost':
                super().commit()
            error = sqlite3.OperationalError('injected commit uncertainty')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        def rollback(self):
            super().rollback()
            if failure == 'rollback_failed':
                raise RuntimeError('rollback acknowledgement missing')
        def close(self):
            super().close()
            if failure == 'close_failed':
                raise RuntimeError('close acknowledgement missing')
    def write(db):
        calls.append(1)
        db.execute('INSERT INTO records VALUES (9)')
    with module.health_context(Health()), pytest.raises((sqlite3.OperationalError, RuntimeError)):
        module.run_sql_transaction(lambda: sqlite3.connect(database, factory=Connection), write)
    assert calls == [1]
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT count(*) FROM records').fetchone()[0] == int(failure == 'ack_lost')


def test_no_health_busy_remains_single_attempt(database):
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    opened = []
    def connect():
        opened.append(1)
        return sqlite3.connect(database, timeout=0)
    try:
        with module.health_context(None), pytest.raises(sqlite3.OperationalError):
            module.run_sql_transaction(connect, lambda db: pytest.fail('body ran'))
    finally:
        blocker.close()
    assert opened == [1]


def test_live_cursor_is_rejected_and_rolled_back(database):
    with module.health_context(Health()), pytest.raises(TypeError, match='consume its cursor'):
        module.run_sql_transaction(lambda: sqlite3.connect(database),
                                  lambda db: db.execute('INSERT INTO records VALUES (1)'))
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT count(*) FROM records').fetchone()[0] == 0


def test_retry_check_stops_before_second_connection(database):
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    opened = []
    def connect():
        opened.append(1)
        return sqlite3.connect(database, timeout=0)
    try:
        with module.health_context(Health()):
            assert module.run_sql_transaction(connect, lambda db: None, retry_check=lambda: False) is False
    finally:
        blocker.close()
    assert opened == [1]


@pytest.mark.parametrize('mode', ['deadline', 'nested', 'claim_lost'])
def test_retry_boundaries_do_not_start_another_attempt(database, monkeypatch, mode):
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    opened = []
    health = Health()
    if mode == 'deadline':
        health.deadline = time.monotonic() - 1
    elif mode == 'nested':
        monkeypatch.setattr(module._commit_local, 'health', health, raising=False)
    else:
        def lost():
            raise RuntimeError('claim replaced')
        health.check = lost
    def connect():
        opened.append(1)
        return sqlite3.connect(database, timeout=0)
    try:
        with module.health_context(health), pytest.raises((sqlite3.OperationalError, RuntimeError)):
            module.run_sql_transaction(connect, lambda db: pytest.fail('body ran'))
    finally:
        blocker.close()
    assert opened == [1]


def test_factory_failure_releases_mutex_without_replaying():
    mutex = threading.Lock()
    called = []
    def connect():
        called.append(1)
        raise sqlite3.OperationalError('factory owns cleanup of its setup failure')
    with module.health_context(Health()), pytest.raises(sqlite3.OperationalError):
        module.run_sql_transaction(connect, lambda db: None, lock=mutex)
    assert called == [1]
    assert mutex.acquire(blocking=False)
    mutex.release()


from test_execution_heartbeat_continuity import store
from backend.investigation_creation.worker import _LeaseHeartbeat


def test_actual_run_fence_busy_rolls_back_before_replay(database, store):
    ready, release = threading.Event(), threading.Event()
    errors, proofs, calls = [], [], []
    def writer():
        try:
            with sqlite3.connect(store.db_path) as db:
                db.execute('BEGIN IMMEDIATE')
                ready.set()
                assert release.wait(3)
        except BaseException as error:
            errors.append(error)
    class Connection(module.FencedConnection):
        def commit(self):
            try:
                return super().commit()
            except module.RunFenceBusy as error:
                proofs.append((error.run_connection_closed,
                               error.target_rollback_connection is self, self.in_transaction))
                release.set()
                raise
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30,
                         lease_timeout_seconds=5) as health:
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            assert ready.wait(2)
            def write(db):
                calls.append(1)
                db.execute('INSERT INTO records VALUES (4)')
                return 4
            with module.health_context(health):
                assert module.run_sql_transaction(lambda: sqlite3.connect(database, factory=Connection), write) == 4
        finally:
            release.set()
            thread.join(3)
    assert not errors and not thread.is_alive()
    assert proofs == [(True, True, False)] and calls == [1, 1]
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT value FROM records').fetchall() == [(4,)]


def test_fault_injected_native_body_busy_rolls_back_partial_insert(database, tmp_path):
    # BEGIN IMMEDIATE normally prevents this target's native writer conflict.
    # Inject an actual SQLite BUSY obtained from a separate locked database.
    other = tmp_path / 'blocked.db'
    blocker = sqlite3.connect(other)
    blocker.execute('CREATE TABLE marker (n)')
    blocker.execute('BEGIN IMMEDIATE')
    attempts = []
    def write(db):
        attempts.append(1)
        db.execute('INSERT INTO records VALUES (5)')
        if len(attempts) == 1:
            probe = sqlite3.connect(other, timeout=0)
            try:
                probe.execute('BEGIN IMMEDIATE')
            finally:
                probe.close()
        return 5
    try:
        with module.health_context(Health()):
            assert module.run_sql_transaction(lambda: sqlite3.connect(database), write) == 5
    finally:
        blocker.close()
    assert attempts == [1, 1]
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT value FROM records').fetchall() == [(5,)]


@pytest.mark.parametrize('controller_enabled', [False, True], ids=['frozen_deadline', 'cumulative_budget'])
def test_renewing_health_cannot_extend_transaction_wait_bound(database, controller_enabled):
    from backend.audit_agent.collection_wait import CollectionWaitController, RecoveryWaitExhausted
    health = Health()
    health.deadline = time.monotonic() + .04
    def renewed(*, timeout):
        health.deadline = time.monotonic() + 100
    health.checkpoint_once = renewed
    if controller_enabled:
        health.collection_wait_controller = CollectionWaitController(health, database, 'run', 'claim', limit_ms=30)
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    started = time.monotonic()
    try:
        with module.health_context(health), pytest.raises(RecoveryWaitExhausted if controller_enabled else sqlite3.OperationalError):
            module.run_sql_transaction(lambda: sqlite3.connect(database, timeout=10), lambda db: pytest.fail('body ran'))
    finally:
        blocker.close()
    assert time.monotonic() - started < .5
    if controller_enabled:
        assert health.collection_wait_controller.used_ms == 30
        assert not health.collection_wait_controller.active


def test_live_controller_checks_changed_claim_before_retry(database):
    from backend.audit_agent.collection_wait import CollectionWaitController
    from backend.investigation_creation.errors import LeaseLostError
    health = Health()
    health.collection_wait_controller = CollectionWaitController(health, database, 'run', 'claim', limit_ms=100)
    opened = []
    def lost(*, timeout):
        raise LeaseLostError('claim replaced')
    health.checkpoint_once = lost
    def connect():
        opened.append(1)
        return sqlite3.connect(database, timeout=0)
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    try:
        with module.health_context(health), pytest.raises(LeaseLostError):
            module.run_sql_transaction(connect, lambda db: pytest.fail('body ran'))
    finally:
        blocker.close()
    assert opened == [1] and not health.collection_wait_controller.active


def test_actual_owned_run_writer_never_replays_nested_local_write(database, store, monkeypatch):
    from backend.investigation_creation.contracts import RunStatus
    from backend.investigation_creation.worker import _LeaseHeartbeat
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'app_auth_mode', 'disabled')
    opened = []
    def connect():
        opened.append(1)
        return sqlite3.connect(database, factory=module.FencedConnection)
    blocker = sqlite3.connect(database)
    blocker.execute('BEGIN IMMEDIATE')
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    try:
        with module.health_context(health):
            with pytest.raises(sqlite3.OperationalError):
                with module.owned_run_writer(store, 'run', 'claim', RunStatus.RUNNING) as run_db:
                    run_db.execute("UPDATE investigation_runs SET updated_at='projection'")
                    module.run_sql_transaction(connect, lambda db: pytest.fail('write ran'))
    finally:
        blocker.close()
    assert opened == [1]
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT updated_at FROM investigation_runs WHERE id='run'").fetchone()[0] == ''
