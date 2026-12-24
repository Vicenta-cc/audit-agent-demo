"""Execution-chain writes retry only their closed local transaction."""
import sqlite3
import pytest

from backend.audit_agent.job_store import JobStore
from backend.investigation_creation.execution_health import FencedConnection, health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from tests.test_execution_heartbeat_continuity import store


def action(jobs, operation):
    return {
        'update': lambda: jobs.update('job', status='analysis_running'),
        'control': lambda: jobs.update_control('job', analysis_paused=True),
        'log': lambda: jobs.log('job', 'one persisted message'),
        'checkpoint': lambda: jobs.advance_creator_checkpoint('job', 0, '', 'next'),
    }[operation]


def assert_effect(jobs, operation):
    row = jobs.get('job')
    if operation == 'update':
        assert row['status'] == 'analysis_running'
    elif operation == 'control':
        assert row['control']['analysis_paused'] is True
    elif operation == 'checkpoint':
        assert row['creator_checkpoint'] == 'next'
    else:
        with sqlite3.connect(jobs.db_path) as db:
            assert db.execute("SELECT count(*) FROM job_logs WHERE message='one persisted message'").fetchone()[0] == 1


@pytest.mark.parametrize('operation', ['update', 'control', 'log', 'checkpoint'])
@pytest.mark.parametrize('blocked', ['target', 'run'])
def test_actual_contention_closes_attempt_releases_mutex_and_checks_claim(store, tmp_path, monkeypatch, operation, blocked):
    jobs = JobStore(tmp_path/'jobs.db')
    jobs.create(job_id='job')
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30, lease_timeout_seconds=3)
    blocker = sqlite3.connect(jobs.db_path if blocked == 'target' else store.db_path, timeout=0)
    blocker.execute('BEGIN IMMEDIATE')
    connections, trace, checks = [], [], []
    original_connect = jobs._connect
    def connect():
        db = original_connect()
        connections.append(db)
        db.set_trace_callback(trace.append)
        return db
    monkeypatch.setattr(jobs, '_connect', connect)
    checkpoint = health.checkpoint_once
    def release(**kw):
        assert jobs._lock.acquire(blocking=False)
        jobs._lock.release()
        with pytest.raises(sqlite3.ProgrammingError):
            connections[-1].execute('SELECT 1')
        blocker.rollback()
        checks.append(1)
        return checkpoint(**kw)
    monkeypatch.setattr(health, 'checkpoint_once', release)
    try:
        with health_context(health):
            action(jobs, operation)()
    finally:
        blocker.close()
    assert checks == [1]
    assert trace.count('COMMIT') == 1
    assert_effect(jobs, operation)


@pytest.mark.parametrize('operation', ['update', 'control', 'log', 'checkpoint'])
def test_commit_lost_is_not_replayed(store, tmp_path, monkeypatch, operation):
    jobs = JobStore(tmp_path/'jobs.db')
    jobs.create(job_id='job')
    commits = []
    class LostCommit(FencedConnection):
        def commit(self):
            super().commit()
            commits.append(1)
            raise sqlite3.OperationalError('commit acknowledgement lost')
    def connect():
        db = sqlite3.connect(jobs.db_path, factory=LostCommit)
        db.row_factory = sqlite3.Row
        return db
    monkeypatch.setattr(jobs, '_connect', connect)
    with health_context(_LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)), pytest.raises(sqlite3.OperationalError, match='acknowledgement lost'):
        action(jobs, operation)()
    assert commits == [1]
    assert_effect(jobs, operation)
