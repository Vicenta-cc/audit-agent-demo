"""Actual SQLite contention and exact-attempt confirmation, without platform I/O."""
from datetime import datetime, timezone
import sqlite3
import threading
import time

import pytest

from backend.investigation_creation.errors import LeaseLostError
from backend.investigation_creation.store import InvestigationCreationStore
from backend.investigation_creation.worker import _LeaseHeartbeat
from tests.test_cleanup_renewal_isolation import independent_writer


@pytest.fixture
def store(tmp_path):
    value = InvestigationCreationStore.__new__(InvestigationCreationStore)
    value.db_path = tmp_path / 'heartbeat.sqlite3'
    value.clock = lambda: datetime.now(timezone.utc)
    with sqlite3.connect(value.db_path) as db:
        db.executescript("""
            CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT,
                heartbeat_at TEXT,updated_at TEXT);
            INSERT INTO investigation_runs VALUES('run','claim','RUNNING','','');
            CREATE TABLE ticks(stamp TEXT);
            CREATE TRIGGER tick AFTER UPDATE ON investigation_runs BEGIN
                INSERT INTO ticks VALUES(NEW.heartbeat_at);
            END;
        """)
    return value


def until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'condition did not become true'
        time.sleep(.02)


@pytest.mark.parametrize('duration', [3, 6, 32])
def test_independent_writer_recovers_same_live_lease_beyond_old_sqlite_timeout(store, duration):
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05,
                         lease_timeout_seconds=45) as lease:
        before = store.heartbeat_receipt('run', 'claim')
        with independent_writer(store.db_path):
            time.sleep(duration)
            lease.check()
            assert lease._thread.is_alive() and not lease._lost.is_set()
        until(lambda: store.heartbeat_receipt('run', 'claim') != before)
        lease.checkpoint()
        assert lease._thread.is_alive()


def test_intermittent_writers_do_not_restart_the_keeper(store):
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05,
                         lease_timeout_seconds=5) as lease:
        thread = lease._thread
        for _ in range(3):
            before = store.heartbeat_receipt('run', 'claim')
            with independent_writer(store.db_path):
                time.sleep(.3)
            until(lambda: store.heartbeat_receipt('run', 'claim') != before)
            lease.checkpoint()
            assert lease._thread is thread


def test_continuous_busy_expires_without_resetting_deadline(store):
    with pytest.raises(LeaseLostError):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05,
                             lease_timeout_seconds=1) as lease:
            with independent_writer(store.db_path):
                deadline = lease.deadline
                until(lease._lost.is_set, 3)
                assert lease.deadline == deadline
                lease.check()
    assert not lease._thread.is_alive()


def test_changed_claim_stops_before_the_next_checkpoint(store):
    with pytest.raises(LeaseLostError):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
            with sqlite3.connect(store.db_path) as db:
                db.execute("UPDATE investigation_runs SET claim_token='replacement'")
            lease.checkpoint()
    assert lease._lost.is_set()


def test_committed_but_ack_lost_reads_exact_receipt_without_rewrite(store, monkeypatch):
    write = store.heartbeat_attempt
    calls = []
    def uncertain(*args, **kwargs):
        calls.append(args[2])
        write(*args, **kwargs)
        raise sqlite3.OperationalError('injected lost acknowledgement')
    monkeypatch.setattr(store, 'heartbeat_attempt', uncertain)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        lease.checkpoint()
        assert len(calls) == 1
        assert store.heartbeat_receipt('run', 'claim') == calls[0]
        with sqlite3.connect(store.db_path) as db:
            assert db.execute('SELECT count(*) FROM ticks').fetchone()[0] == 1


def test_unknown_without_matching_receipt_does_not_replay(store, monkeypatch):
    calls = []
    def uncertain(*args, **kwargs):
        calls.append(args[2])
        raise sqlite3.OperationalError('injected unknown outcome')
    monkeypatch.setattr(store, 'heartbeat_attempt', uncertain)
    with pytest.raises(LeaseLostError, match='unknown'):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05):
            pytest.fail('unknown renewal granted execution')
    assert len(calls) == 1
    assert store.heartbeat_receipt('run', 'claim') == ''


def test_late_committed_reply_never_revives_expired_health(store, monkeypatch):
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    write = store.heartbeat_attempt
    def late(*args, **kwargs):
        result = write(*args, **kwargs)
        lease._deadline = time.monotonic() - .01
        return result
    monkeypatch.setattr(store, 'heartbeat_attempt', late)
    with pytest.raises(LeaseLostError):
        lease._renew()
    assert lease._lost.is_set()
    with pytest.raises(LeaseLostError):
        lease.check()


def test_initial_old_lease_cannot_buy_a_fresh_ttl(store):
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE investigation_runs SET heartbeat_at='2000-01-01T00:00:00+00:00'")
    with pytest.raises(LeaseLostError):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
            pytest.fail('expired initial permission was renewed')


def test_new_context_cannot_mistake_prior_same_clock_stamp_for_its_unknown_write(store, monkeypatch):
    now = store.clock()
    store.clock = lambda: now
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        pass
    prior = store.heartbeat_receipt('run', 'claim')
    calls = []
    def uncertain(*args, **kwargs):
        calls.append(args[2])
        raise sqlite3.OperationalError('unknown, no commit')
    monkeypatch.setattr(store, 'heartbeat_attempt', uncertain)
    with pytest.raises(LeaseLostError, match='unknown'):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
            pytest.fail('prior receipt incorrectly confirmed new attempt')
    assert len(calls) == 1 and calls[0] != prior


@pytest.mark.parametrize('repair', ['schema', 'truncation'])
def test_report_client_stops_internal_repair_after_claim_replaced(store, monkeypatch, repair):
    from backend.reporting.qwen_report_client import QwenReportClient
    from backend.reporting.contracts import OutlinePlan
    calls = []
    with pytest.raises(LeaseLostError):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
            client = QwenReportClient(api_key='offline-placeholder')
            def response(*args, **kwargs):
                calls.append(1)
                with sqlite3.connect(store.db_path) as db:
                    db.execute("UPDATE investigation_runs SET claim_token='replacement'")
                return '{', {'finish_reason': 'length' if repair == 'truncation' else 'stop'}
            monkeypatch.setattr(client, '_request', response)
            client.generate_structured(messages=[], response_model=OutlinePlan,
                allow_repair=repair == 'schema', allow_truncation_repair=repair == 'truncation')
    assert calls == [1]


@pytest.mark.parametrize('duration,ttl,expired', [(.2, 5, False), (1.2, .8, True)])
def test_report_publication_rechecks_after_waiting_for_sqlite_writer(
        store, monkeypatch, tmp_path, duration, ttl, expired):
    from concurrent.futures import ThreadPoolExecutor
    from backend.reporting.store import ReportStore
    from backend.investigation_creation.execution_health import health_context
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'app_auth_mode', 'disabled')
    reports = ReportStore(tmp_path / 'reports.sqlite3')
    generation = reports.create_generation('job', model='offline', prompt_version='test')
    version = generation['report_version_id']
    reports.save_source_snapshot(dict(snapshot_id='snapshot', report_version_id=version,
        task_id='job', task_status='completed', source_hash='source', finding_ids=[],
        evidence_ids=[], data_quality_warnings=[], statistic_inputs={},
        generated_at='2026-11-24T00:00:00+00:00', snapshot_hash='snapshot'))
    began = threading.Event()
    connect = reports._connect
    def traced():
        db = connect()
        db.set_trace_callback(lambda sql: began.set() if sql == 'BEGIN IMMEDIATE' else None)
        return db
    monkeypatch.setattr(reports, '_connect', traced)
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05, lease_timeout_seconds=ttl)
    lease.__enter__()
    try:
        def publish():
            with health_context(lease):
                return reports.publish_version(report_version_id=version, title='offline',
                    body_markdown='', body_json={}, sections=[], citation_details={})
        with ThreadPoolExecutor(max_workers=1) as pool:
            with independent_writer(store.db_path), independent_writer(reports.db_path):
                future = pool.submit(publish)
                assert began.wait(2), 'publication never attempted its write transaction'
                time.sleep(duration)
            if expired:
                with pytest.raises(LeaseLostError):
                    future.result(timeout=4)
            else:
                assert future.result(timeout=4)['status'] == 'published'
        assert reports.get_version(version)['status'] == ('draft' if expired else 'published')
    finally:
        lease.__exit__(Exception if expired else None, None, None)


@pytest.mark.parametrize('close_fails', [False, True])
def test_read_busy_requires_successful_close_before_certifying_retry(store, monkeypatch, close_fails):
    busy = sqlite3.OperationalError('injected read busy')
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
    class Connection:
        def execute(self, *args):
            raise busy
        def close(self):
            if close_fails:
                raise sqlite3.OperationalError('injected unknown close')
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: Connection())
    with pytest.raises(sqlite3.Error) as caught:
        store.heartbeat_receipt('run', 'claim')
    assert bool(getattr(caught.value, 'execution_claim_read_closed', False)) == (not close_fails)


def test_successful_context_exit_waits_for_short_read_busy(store):
    from concurrent.futures import ThreadPoolExecutor
    locked, release = threading.Event(), threading.Event()
    def writer():
        with sqlite3.connect(store.db_path) as db:
            db.execute('BEGIN EXCLUSIVE')
            locked.set()
            assert release.wait(3)
            db.rollback()
    with ThreadPoolExecutor(max_workers=1) as pool:
        lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.05, lease_timeout_seconds=3)
        lease.__enter__()
        future = pool.submit(writer)
        assert locked.wait(2)
        timer = threading.Timer(.5, release.set)
        timer.start()
        try:
            lease.__exit__(None, None, None)
            assert not lease._thread.is_alive()
            # The final ownership read succeeded despite BUSY. Once exit sets
            # stop, a racing renewal is intentionally fenced and may set lost;
            # a stopped lease cannot authorize further work in either schedule.
            with pytest.raises(LeaseLostError):
                lease.check()
        finally:
            release.set()
            timer.join()
            future.result(2)


def test_unconfirmed_read_close_never_enters_busy_retry(store, monkeypatch):
    calls = []
    def unknown(*args, **kwargs):
        calls.append(1)
        error = sqlite3.OperationalError('unknown close outcome')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error
    monkeypatch.setattr(store, 'heartbeat_receipt', unknown)
    with pytest.raises(LeaseLostError):
        with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
            pytest.fail('unknown close accepted')
    assert calls == [1]


def test_exit_fences_renewal_committed_before_stop_without_failing_final_read(store, monkeypatch):
    committed, release = threading.Event(), threading.Event()
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=.01,
                            lease_timeout_seconds=3)
    original = store.heartbeat_attempt
    def paused_reply(*args, **kwargs):
        result = original(*args, **kwargs)
        if threading.current_thread() is lease._thread:
            committed.set()
            assert release.wait(3)
        return result
    monkeypatch.setattr(store, 'heartbeat_attempt', paused_reply)
    lease.__enter__()
    assert committed.wait(2)
    def release_after_stop():
        assert lease._stop.wait(2)
        release.set()
    helper = threading.Thread(target=release_after_stop)
    helper.start()
    try:
        lease.__exit__(None, None, None)  # Final claim read succeeds before stop.
        assert not lease._thread.is_alive()
        assert lease._lost.is_set()  # The late renewal cannot revive an exited lease.
        with pytest.raises(LeaseLostError):
            lease.check()
    finally:
        release.set()
        helper.join(2)
        lease._thread.join(2)
