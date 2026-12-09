"""Only proven pre-commit Run-fence contention may retry an analysis claim."""
from contextlib import contextmanager
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from backend.audit_agent.ingestion import IngestionStore
from backend.audit_agent.collection_wait import bind_on_health
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.investigation_creation.execution_health import FencedConnection, RunFenceBusy, health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from backend.investigation_creation.errors import LeaseLostError
from tests.test_execution_heartbeat_continuity import store


@pytest.fixture
def claim(store, tmp_path, monkeypatch):
    ingestion = IngestionStore.__new__(IngestionStore)
    ingestion.db_path = tmp_path / 'target.sqlite3'
    ingestion._lock = threading.Lock()
    ingestion._task_scopes = {}
    with sqlite3.connect(ingestion.db_path) as db:
        db.executescript("""
            CREATE TABLE contents(id INTEGER PRIMARY KEY,platform TEXT,content_key TEXT,
                                  analyze_status TEXT,last_seen_at TEXT);
            CREATE TABLE task_contents(task_id TEXT,content_id INTEGER,analyze_status TEXT,updated_at TEXT);
            INSERT INTO contents VALUES(1,'dy','one','queued','');
            INSERT INTO contents VALUES(2,'dy','two','queued','');
            INSERT INTO task_contents VALUES('task',1,'queued','');
            INSERT INTO task_contents VALUES('task',2,'queued','');
        """)
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    controller = bind_on_health(health, db_path=store.db_path, run_id='run', claim_token='claim')
    connections, sql = [], []
    connect = ingestion._connect
    def traced():
        db = connect()
        connections.append(db)
        db.set_trace_callback(sql.append)
        return db
    monkeypatch.setattr(ingestion, '_connect', traced)
    def status():
        with sqlite3.connect(ingestion.db_path) as db:
            return db.execute("SELECT analyze_status FROM task_contents WHERE content_id=1").fetchone()[0]
    return SimpleNamespace(ingestion=ingestion, health=health, controller=controller,
                           connections=connections, sql=sql, status=status, store=store)


@contextmanager
def run_writer(claim):
    db = sqlite3.connect(claim.store.db_path, timeout=0)
    db.execute('BEGIN IMMEDIATE')
    try:
        yield db
    finally:
        db.rollback()
        db.close()


def invoke(claim, **kwargs):
    with health_context(claim.health):
        return claim.ingestion.claim_content_for_analysis('task', 'dy', 'one', **kwargs)


def assert_closed(claim):
    for connection in claim.connections:
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connection.execute('SELECT 1')


def test_known_fence_failure_retries_after_both_writers_and_mutex_released(claim):
    checks = []
    with run_writer(claim) as writer:
        def allowed():
            assert_closed(claim)
            assert claim.ingestion._lock.acquire(blocking=False)
            claim.ingestion._lock.release()
            with sqlite3.connect(claim.ingestion.db_path, timeout=0) as probe:
                probe.execute('BEGIN IMMEDIATE')
                assert probe.execute('SELECT analyze_status FROM task_contents WHERE content_id=1').fetchone()[0] == 'queued'
            checks.append(True)
            writer.rollback()
            return True
        assert invoke(claim, retry_check=allowed) is True
    assert len(claim.connections) == 2 and len(checks) == 2
    assert claim.sql.count('ROLLBACK') == 1 and claim.sql.count('COMMIT') == 1
    assert claim.status() == 'analyzing'
    assert claim.controller.used_ms >= 10 and not claim.controller.active
    assert_closed(claim)


@pytest.mark.parametrize('missing', ['controller', 'callback', 'disabled_policy'])
def test_existing_failure_when_retry_contract_is_absent(claim, missing):
    calls = []
    if missing == 'controller':
        del claim.health.collection_wait_controller
    if missing == 'disabled_policy':
        claim.health.collection_wait_enabled = False
    kwargs = {} if missing == 'callback' else {'retry_check': lambda: calls.append(True) or True}
    with run_writer(claim), pytest.raises(RunFenceBusy) as caught:
        invoke(claim, **kwargs)
    assert caught.value.run_connection_closed
    assert caught.value.target_rollback_connection is claim.connections[0]
    assert len(claim.connections) == 1 and not calls and claim.status() == 'queued'
    assert_closed(claim)


def test_no_health_keeps_unfenced_original_behavior(claim):
    calls = []
    with run_writer(claim):
        assert claim.ingestion.claim_content_for_analysis('task', 'dy', 'one',
            retry_check=lambda: calls.append(True) or True)
    assert not calls and len(claim.connections) == 1
    assert_closed(claim)


@pytest.mark.parametrize('control', ['cancel', 'pause'])
def test_retry_control_stops_before_reclaim(claim, control):
    checks = []
    def stop():
        checks.append(control)
        return False
    with run_writer(claim):
        assert invoke(claim, retry_check=stop) is False
    assert checks == [control] and claim.status() == 'queued'
    assert len(claim.connections) == 1 and not claim.controller.active


def test_retry_rechecks_actual_claim_before_next_target_write(claim):
    with run_writer(claim) as writer:
        def replaced():
            writer.execute("UPDATE investigation_runs SET claim_token='replacement'")
            writer.commit()
            return True
        with pytest.raises(LeaseLostError):
            invoke(claim, retry_check=replaced)
    assert len(claim.connections) == 1 and claim.status() == 'queued'


def test_retry_rechecks_analysis_limit(claim):
    with run_writer(claim) as writer:
        def another_item_finished():
            writer.rollback()
            with sqlite3.connect(claim.ingestion.db_path) as db:
                db.execute("UPDATE task_contents SET analyze_status='completed' WHERE content_id=2")
            return True
        assert invoke(claim, analyze_limit=1, retry_check=another_item_finished) is False
    assert len(claim.connections) == 2 and claim.status() == 'queued'


def test_claim_wait_uses_existing_budget_and_deferred_reason(claim):
    claim.controller.limit_ms = 5
    with run_writer(claim), pytest.raises(RecoveryDeferred) as caught:
        invoke(claim, retry_check=lambda: True)
    assert caught.value.reason == 'wait_budget_exhausted'
    assert len(claim.connections) == 1 and claim.status() == 'queued'
    assert claim.controller.used_ms == 5 and not claim.controller.active


def test_actual_target_commit_busy_is_not_replayed(claim):
    reader = sqlite3.connect(claim.ingestion.db_path)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM task_contents').fetchall()
    calls = []
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            invoke(claim, retry_check=lambda: calls.append(True) or True)
        assert not isinstance(caught.value, RunFenceBusy)
        assert caught.value.sqlite_errorcode & 255 == sqlite3.SQLITE_BUSY
    finally:
        reader.rollback()
        reader.close()
    assert not calls and len(claim.connections) == 1 and claim.status() == 'queued'
    assert claim.sql.count('COMMIT') == 1
    assert_closed(claim)


@pytest.mark.parametrize('failed', ['rollback', 'close'])
def test_target_cleanup_failure_invalidates_retry_proof(claim, monkeypatch, failed):
    calls, connections = [], []
    class Broken(FencedConnection):
        def rollback(self):
            if failed == 'rollback':
                raise sqlite3.OperationalError('rollback unavailable')
            return super().rollback()
        def close(self):
            if failed == 'close':
                raise sqlite3.OperationalError('close unavailable')
            return super().close()
    def connect():
        db = sqlite3.connect(claim.ingestion.db_path, factory=Broken)
        db.row_factory = sqlite3.Row
        connections.append(db)
        return db
    monkeypatch.setattr(claim.ingestion, '_connect', connect)
    try:
        with run_writer(claim), pytest.raises(sqlite3.OperationalError):
            invoke(claim, retry_check=lambda: calls.append(True) or True)
        assert len(connections) == 1 and not calls
    finally:
        for db in connections:
            try:
                sqlite3.Connection.rollback(db)
            except sqlite3.ProgrammingError:
                pass
            sqlite3.Connection.close(db)
    assert claim.status() == 'queued'


def test_non_busy_run_failure_has_no_retry_capability(claim):
    with sqlite3.connect(claim.store.db_path) as db:
        db.execute('DROP TABLE investigation_runs')
    calls = []
    with pytest.raises(sqlite3.OperationalError) as caught:
        invoke(claim, retry_check=lambda: calls.append(True) or True)
    assert not isinstance(caught.value, RunFenceBusy)
    assert not calls and len(claim.connections) == 1 and claim.status() == 'queued'
    assert_closed(claim)


def test_committed_but_acknowledgement_unknown_is_never_replayed(claim, monkeypatch):
    calls, connections = [], []
    class LostCommitAck(FencedConnection):
        def commit(self):
            super().commit()
            error = sqlite3.OperationalError('lost commit acknowledgement')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
    def connect():
        db = sqlite3.connect(claim.ingestion.db_path, factory=LostCommitAck)
        db.row_factory = sqlite3.Row
        connections.append(db)
        return db
    monkeypatch.setattr(claim.ingestion, '_connect', connect)
    with pytest.raises(sqlite3.OperationalError) as caught:
        invoke(claim, retry_check=lambda: calls.append(True) or True)
    assert not isinstance(caught.value, RunFenceBusy)
    assert len(connections) == 1 and not calls
    assert claim.status() == 'analyzing'  # The actual COMMIT already happened.


@pytest.mark.parametrize('failed', ['rollback', 'close'])
def test_run_connection_cleanup_failure_never_certifies_fence_busy(claim, monkeypatch, failed):
    calls, connections = [], []
    connect = sqlite3.connect
    class BrokenRun(sqlite3.Connection):
        def rollback(self):
            if failed == 'rollback':
                raise sqlite3.OperationalError('Run rollback unavailable')
            return super().rollback()
        def close(self):
            if failed == 'close':
                raise sqlite3.OperationalError('Run close unavailable')
            return super().close()
    def routed(path, *args, **kwargs):
        if str(path) == str(claim.store.db_path):
            kwargs['factory'] = BrokenRun
            db = connect(path, *args, **kwargs)
            connections.append(db)
            return db
        return connect(path, *args, **kwargs)
    try:
        with run_writer(claim):
            monkeypatch.setattr(sqlite3, 'connect', routed)
            with pytest.raises(sqlite3.OperationalError) as caught:
                invoke(claim, retry_check=lambda: calls.append(True) or True)
            assert not isinstance(caught.value, RunFenceBusy)
    finally:
        for db in connections:
            try:
                sqlite3.Connection.rollback(db)
            except sqlite3.ProgrammingError:
                pass
            sqlite3.Connection.close(db)
    assert len(claim.connections) == 1 and not calls and claim.status() == 'queued'
    assert_closed(claim)


def test_cancel_arriving_during_retry_pause_prevents_second_claim(claim):
    calls = []
    def allowed():
        calls.append(True)
        return len(calls) == 1
    with run_writer(claim):
        assert invoke(claim, retry_check=allowed) is False
    assert len(calls) == 2 and len(claim.connections) == 1
    assert claim.status() == 'queued' and claim.controller.used_ms >= 10
    assert not claim.controller.active
