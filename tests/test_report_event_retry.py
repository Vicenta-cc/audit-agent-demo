"""Real SQLite event transactions: retry only proven, closed pre-COMMIT work."""
from contextlib import contextmanager
from types import SimpleNamespace
import sqlite3
import threading
import time

import pytest

from backend.reporting.store import ReportStore
from backend.investigation_creation.execution_health import FencedConnection, RunFenceBusy, health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from backend.investigation_creation.errors import LeaseLostError
from backend.audit_agent.collection_wait import bind_on_health, RecoveryWaitExhausted
from tests.test_execution_heartbeat_continuity import store


@pytest.fixture
def event_store(store, tmp_path, monkeypatch):
    report = ReportStore.__new__(ReportStore)
    report.db_path = tmp_path / 'events.sqlite3'
    with sqlite3.connect(report.db_path) as db:
        db.executescript('CREATE TABLE report_run_events(id INTEGER PRIMARY KEY,run_id TEXT,node_name TEXT,event TEXT,detail_json TEXT,created_at TEXT); CREATE TABLE probe(value TEXT);')
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30, lease_timeout_seconds=3)
    result = SimpleNamespace(report=report, store=store, health=health, connections=[], sql=[], factory=FencedConnection)
    def connect():
        db = sqlite3.connect(report.db_path, factory=result.factory, timeout=2)
        db.row_factory = sqlite3.Row
        result.connections.append(db)
        db.set_trace_callback(result.sql.append)
        return db
    monkeypatch.setattr(report, '_connect', connect)
    return result


def invoke(e):
    with health_context(e.health):
        e.report.record_run_event('report-run', 'overview', 'validated', {'count': 1})


def count(e):
    with sqlite3.connect(e.report.db_path) as db:
        return db.execute('SELECT count(*) FROM report_run_events').fetchone()[0]


def closed(e):
    for db in e.connections:
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            db.execute('SELECT 1')


@contextmanager
def writer(e):
    db = sqlite3.connect(e.store.db_path, timeout=0)
    db.execute('BEGIN IMMEDIATE')
    try:
        yield db
    finally:
        db.rollback()
        db.close()


def test_real_reverse_lock_order_releases_target_before_wait_and_commits_once(event_store, monkeypatch):
    e = event_store
    entered, target_written = threading.Event(), threading.Event()
    failures = []
    class Ordered(FencedConnection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql.startswith('INSERT INTO report_run_events'):
                entered.set()
            return result
    e.factory = Ordered
    def inverse_writer():
        try:
            with sqlite3.connect(e.store.db_path) as run:
                run.execute('BEGIN IMMEDIATE')
                ready.set()
                assert entered.wait(2)
                with sqlite3.connect(e.report.db_path, timeout=2) as target:
                    target.execute("INSERT INTO probe VALUES('other writer')")
                target_written.set()
        except BaseException as exc:
            failures.append(exc)
    ready = threading.Event()
    t = threading.Thread(target=inverse_writer)
    t.start()
    assert ready.wait(2)
    checkpoint = e.health.checkpoint_once
    def verified(**kw):
        closed(e)
        assert target_written.wait(2)
        with sqlite3.connect(e.report.db_path, timeout=0) as probe:
            probe.execute('BEGIN IMMEDIATE')
        return checkpoint(**kw)
    monkeypatch.setattr(e.health, 'checkpoint_once', verified)
    try:
        invoke(e)
    finally:
        t.join(3)
    assert not t.is_alive() and not failures
    assert count(e) == 1 and len(e.connections) == 2
    assert e.sql.count('ROLLBACK') == 1 and e.sql.count('COMMIT') == 1
    closed(e)


def test_real_commit_busy_is_not_replayed(event_store):
    e = event_store
    reader = sqlite3.connect(e.report.db_path)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM report_run_events').fetchall()
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            invoke(e)
        assert not isinstance(caught.value, RunFenceBusy)
    finally:
        reader.rollback()
        reader.close()
    assert count(e) == 0 and len(e.connections) == 1
    closed(e)


def test_successful_commit_lost_ack_is_not_replayed(event_store):
    e = event_store
    class LostAck(FencedConnection):
        def commit(self):
            super().commit()
            error = sqlite3.OperationalError('lost acknowledgement')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
    e.factory = LostAck
    with pytest.raises(sqlite3.OperationalError):
        invoke(e)
    assert count(e) == 1 and len(e.connections) == 1
    closed(e)


@pytest.mark.parametrize('which', ['run', 'target'])
@pytest.mark.parametrize('operation', ['rollback', 'close'])
def test_cleanup_failure_never_replays(event_store, monkeypatch, which, operation):
    e = event_store
    native = sqlite3.connect
    broken = []
    base = FencedConnection if which == 'target' else sqlite3.Connection
    class Broken(base):
        def rollback(self):
            if operation == 'rollback':
                raise sqlite3.OperationalError('injected rollback failure')
            return super().rollback()
        def close(self):
            if operation == 'close':
                raise sqlite3.OperationalError('injected close failure')
            return super().close()
    def routed(path, *args, **kwargs):
        if str(path) == str(e.store.db_path if which == 'run' else e.report.db_path):
            kwargs['factory'] = Broken
            db = native(path, *args, **kwargs)
            broken.append(db)
            return db
        return native(path, *args, **kwargs)
    try:
        with writer(e):
            monkeypatch.setattr(sqlite3, 'connect', routed)
            with pytest.raises(sqlite3.OperationalError):
                invoke(e)
        assert len(e.connections) == 1
    finally:
        monkeypatch.setattr(sqlite3, 'connect', native)
        for db in broken:
            try:
                sqlite3.Connection.rollback(db)
            except sqlite3.ProgrammingError:
                pass
            sqlite3.Connection.close(db)
    assert count(e) == 0


@pytest.mark.parametrize('control', ['claim_replaced', 'stopped'])
def test_control_change_prevents_second_insert(event_store, monkeypatch, control):
    e = event_store
    checkpoint = e.health.checkpoint_once
    with writer(e) as run:
        def changed(**kw):
            if control == 'claim_replaced':
                run.execute("UPDATE investigation_runs SET claim_token='new'")
                run.commit()
            else:
                e.health._stop.set()
                run.rollback()
            return checkpoint(**kw)
        monkeypatch.setattr(e.health, 'checkpoint_once', changed)
        with pytest.raises(LeaseLostError):
            invoke(e)
    assert len(e.connections) == 1 and count(e) == 0


def test_no_health_retains_single_unfenced_transaction(event_store):
    e = event_store
    with writer(e):
        e.report.record_run_event('report-run', 'overview', 'validated')
    assert count(e) == 1 and len(e.connections) == 1
    closed(e)


def test_original_controller_budget_is_not_reset(event_store):
    e = event_store
    controller = bind_on_health(e.health, db_path=e.store.db_path, run_id='run', claim_token='claim')
    controller._used_seconds = controller.limit_ms / 1000
    with writer(e), pytest.raises(RecoveryWaitExhausted):
        invoke(e)
    assert controller.used_ms == controller.limit_ms
    assert len(e.connections) == 1 and count(e) == 0 and not controller.active


def test_rolling_renewal_does_not_extend_frozen_window(event_store, monkeypatch):
    e = event_store
    e.health._deadline = time.monotonic() + .28
    checkpoint = e.health.checkpoint_once
    calls = []
    def renewed(**kw):
        calls.append(True)
        e.health._deadline = time.monotonic() + 3
        return checkpoint(**kw)
    monkeypatch.setattr(e.health, 'checkpoint_once', renewed)
    started = time.monotonic()
    with writer(e), pytest.raises((RunFenceBusy, LeaseLostError)):
        invoke(e)
    assert calls and time.monotonic() - started < .8
    assert count(e) == 0


@pytest.mark.parametrize('proof', [True, False])
def test_ownership_read_busy_never_enters_insert_until_verified(event_store, monkeypatch, proof):
    e = event_store
    receipt = e.store.heartbeat_receipt
    calls = []
    with writer(e) as run:
        def busy_then_read(*args, **kwargs):
            calls.append(len(e.connections))
            if len(calls) == 1:
                run.rollback()
                error = sqlite3.OperationalError('ownership busy')
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                if proof:
                    error.execution_claim_read_closed = True
                raise error
            return receipt(*args, **kwargs)
        monkeypatch.setattr(e.store, 'heartbeat_receipt', busy_then_read)
        if proof:
            invoke(e)
            assert calls == [1, 1] and count(e) == 1 and len(e.connections) == 2
        else:
            with pytest.raises(LeaseLostError):
                invoke(e)
            assert calls == [1] and count(e) == 0 and len(e.connections) == 1


@pytest.mark.parametrize('crossing', ['ownership_check', 'target_lock', 'after_insert'])
def test_window_crossed_during_ownership_or_insert_prevents_commit(event_store, monkeypatch, crossing):
    # Covers these admission/INSERT checkpoints, not the existing final .2s
    # commit-fence tail, which remains bounded by the live execution authority.
    e = event_store
    e.health._deadline = time.monotonic() + .35
    frozen = e.health.deadline
    checkpoint = e.health.checkpoint_once
    threads = []
    if crossing == 'after_insert':
        class SlowInsert(FencedConnection):
            def execute(self, sql, *args, **kwargs):
                result = super().execute(sql, *args, **kwargs)
                if sql.startswith('INSERT INTO report_run_events') and len(e.connections) == 2:
                    time.sleep(max(0, frozen - time.monotonic()) + .04)
                return result
        e.factory = SlowInsert
    with writer(e) as run:
        def cross(**kw):
            run.rollback()
            e.health._deadline = time.monotonic() + 3
            result = checkpoint(**kw)
            if crossing == 'ownership_check':
                time.sleep(max(0, frozen - time.monotonic()) + .04)
            elif crossing == 'target_lock':
                ready = threading.Event()
                def hold_target():
                    with sqlite3.connect(e.report.db_path) as db:
                        db.execute('BEGIN IMMEDIATE')
                        ready.set()
                        time.sleep(max(0, frozen - time.monotonic()) + .04)
                t = threading.Thread(target=hold_target)
                threads.append(t)
                t.start()
                assert ready.wait(2)
            return result
        monkeypatch.setattr(e.health, 'checkpoint_once', cross)
        try:
            with pytest.raises((sqlite3.OperationalError, LeaseLostError)):
                invoke(e)
        finally:
            for t in threads:
                t.join(2)
    assert count(e) == 0


def test_actual_closed_ownership_busy_rechecks_without_new_event_transaction(event_store, monkeypatch):
    e = event_store
    checkpoint = e.health.checkpoint_once
    observed = []
    with writer(e) as run:
        def locked_read(**kw):
            observed.append(len(e.connections))
            if len(observed) == 1:
                run.rollback()
                run.execute('BEGIN EXCLUSIVE')
            else:
                run.rollback()
            return checkpoint(**kw)
        monkeypatch.setattr(e.health, 'checkpoint_once', locked_read)
        invoke(e)
    assert observed == [1, 1]
    assert count(e) == 1 and len(e.connections) == 2
    closed(e)


@pytest.mark.parametrize('crossing', ['ownership_check', 'target_lock', 'after_insert'])
def test_existing_controller_budget_cannot_be_crossed_by_retry(event_store, monkeypatch, crossing):
    e = event_store
    controller = bind_on_health(e.health, db_path=e.store.db_path, run_id='run', claim_token='claim')
    controller.limit_ms = 80
    checkpoint = e.health.checkpoint_once
    threads = []
    if crossing == 'after_insert':
        class SlowInsert(FencedConnection):
            def execute(self, sql, *args, **kwargs):
                result = super().execute(sql, *args, **kwargs)
                if sql.startswith('INSERT INTO report_run_events') and len(e.connections) == 2:
                    time.sleep(controller.remaining_ms / 1000 + .03)
                return result
        e.factory = SlowInsert
    with writer(e) as run:
        def cross(**kw):
            run.rollback()
            result = checkpoint(**kw)
            if crossing == 'ownership_check':
                time.sleep(controller.remaining_ms / 1000 + .03)
            elif crossing == 'target_lock':
                ready = threading.Event()
                def hold_target():
                    with sqlite3.connect(e.report.db_path) as db:
                        db.execute('BEGIN IMMEDIATE')
                        ready.set()
                        time.sleep(controller.remaining_ms / 1000 + .03)
                t = threading.Thread(target=hold_target)
                threads.append(t)
                t.start()
                assert ready.wait(2)
            return result
        monkeypatch.setattr(e.health, 'checkpoint_once', cross)
        try:
            with pytest.raises((sqlite3.OperationalError, RecoveryWaitExhausted)):
                invoke(e)
        finally:
            for t in threads:
                t.join(2)
    assert count(e) == 0 and not controller.active
    assert e.sql.count('COMMIT') == 0
    closed(e)
