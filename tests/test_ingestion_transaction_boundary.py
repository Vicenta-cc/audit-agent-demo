"""Audit results and completion markers survive only proven local contention."""
import sqlite3
import threading
import pytest
from backend.audit_agent.ingestion import AuditResultStore, IngestionStore
from backend.investigation_creation.execution_health import FencedConnection, health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from tests.test_execution_heartbeat_continuity import store


@pytest.mark.parametrize('operation', ['result', 'content', 'task_content'])
@pytest.mark.parametrize('failure', ['busy', 'commit_lost'])
def test_result_and_completion_sql_boundaries(store, tmp_path, monkeypatch, operation, failure):
    if operation == 'result':
        target = AuditResultStore(tmp_path/'target.db')
        write = lambda: target.upsert_result(job_id='job', platform='dy', content_key='one', result={'decision': 'review'})
    else:
        target = IngestionStore.__new__(IngestionStore)
        target.db_path = tmp_path/'target.db'
        target._lock = threading.Lock()
        target._task_scopes = {}
        with sqlite3.connect(target.db_path) as db:
            db.executescript("""
                CREATE TABLE contents(id INTEGER PRIMARY KEY, platform TEXT, content_key TEXT,
                    analyze_status TEXT, result_path TEXT, last_seen_at TEXT);
                CREATE TABLE task_contents(task_id TEXT, content_id INTEGER, analyze_status TEXT,
                    result_path TEXT, audit_result_id INTEGER, updated_at TEXT);
                INSERT INTO contents VALUES(1,'dy','one','analyzing','','');
                INSERT INTO task_contents VALUES('job',1,'analyzing','',NULL,'');
            """)
        write = (lambda: target.mark_content_status('dy','one','completed',task_id='job')) if operation == 'content' else (lambda: target.mark_task_content_status('job','dy','one','completed'))
    health = _LeaseHeartbeat(store, 'run','claim', interval_seconds=30, lease_timeout_seconds=3)
    opened, commits = [], []
    class Connection(FencedConnection):
        def commit(self):
            super().commit()
            commits.append(1)
            if failure == 'commit_lost':
                raise sqlite3.OperationalError('commit acknowledgement lost')
    def connect():
        db = sqlite3.connect(target.db_path, factory=Connection)
        db.row_factory = sqlite3.Row
        opened.append(db)
        return db
    monkeypatch.setattr(target, '_connect', connect)
    blocker = sqlite3.connect(target.db_path)
    if failure == 'busy':
        blocker.execute('BEGIN IMMEDIATE')
    checkpoint = health.checkpoint_once
    def release(**kw):
        assert target._lock.acquire(blocking=False)
        target._lock.release()
        with pytest.raises(sqlite3.ProgrammingError):
            opened[-1].execute('SELECT 1')
        blocker.rollback()
        return checkpoint(**kw)
    monkeypatch.setattr(health, 'checkpoint_once', release)
    try:
        with health_context(health):
            if failure == 'commit_lost':
                with pytest.raises(sqlite3.OperationalError, match='acknowledgement lost'):
                    write()
            else:
                write()
    finally:
        blocker.close()
    assert commits == [1]
    assert len(opened) == (2 if failure == 'busy' else 1)
    with sqlite3.connect(target.db_path) as db:
        if operation == 'result':
            assert db.execute('SELECT count(*) FROM audit_results').fetchone()[0] == 1
        else:
            assert db.execute('SELECT analyze_status FROM task_contents').fetchone()[0] == 'completed'
            assert db.execute('SELECT analyze_status FROM contents').fetchone()[0] == ('completed' if operation == 'content' else 'analyzing')
