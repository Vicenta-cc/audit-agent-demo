"""Upload projection validation shares the publication writer on every attempt."""
from copy import deepcopy
import sqlite3

import pytest

from backend.domain.identity import stable_hash
from backend.investigation_creation.execution_health import FencedConnection, health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from backend.reporting.account_overview import public_account_overview_projection
from backend.reporting.errors import ReportGenerationError
from tests.test_execution_heartbeat_continuity import store
from test_investigation_creation_conversation import creation_stack
from test_upload_reporting import upload_reporting


@pytest.fixture
def upload_publication(upload_reporting, monkeypatch):
    state = upload_reporting(count=2, failed=0)
    captured = {}
    class BeforePublication(Exception):
        pass
    def capture(**kwargs):
        captured.update(deepcopy(kwargs))
        raise BeforePublication('freeze before the SQL publication')
    with monkeypatch.context() as patch:
        patch.setattr(state.reports, 'publish_version', capture)
        with pytest.raises(BeforePublication):
            state.publish()
    assert captured['sections']
    assert captured['account_projection']['statistics']['accounts_applicability'] == 'not_applicable'
    assert state.reports.get_version(captured['report_version_id'])['status'] == 'draft'
    return state.reports, captured


@pytest.mark.parametrize('failure', ['run_busy', 'bad_identity', 'commit_lost'])
def test_upload_publish_uses_only_its_writer_for_snapshot_validation(upload_publication, store, monkeypatch, failure):
    report, payload = upload_publication
    version = payload['report_version_id']
    if failure == 'bad_identity':
        projection = payload['account_projection']
        projection['report_snapshot_hash'] = 'another-upload'
        projection['projection_hash'] = stable_hash({k:v for k,v in projection.items() if k != 'projection_hash'})
        payload['body_json']['account_model'] = public_account_overview_projection(projection)
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30, lease_timeout_seconds=3)
    opened, writers, reads, commits, rollbacks = [], [], [], [], []
    class Connection(FencedConnection):
        def execute(self, sql, *args):
            if sql == 'BEGIN IMMEDIATE':
                writers.append(self)
            if sql.startswith('SELECT * FROM report_source_snapshots') or sql.startswith('SELECT * FROM report_snapshot_'):
                reads.append((self, self.in_transaction, sql))
            return super().execute(sql, *args)
        def commit(self):
            super().commit()
            commits.append(self)
            if failure == 'commit_lost':
                raise sqlite3.OperationalError('publication commit acknowledgement lost')
        def rollback(self):
            rollbacks.append(self)
            return super().rollback()
    def connect():
        db = sqlite3.connect(report.db_path, factory=Connection)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        opened.append(db)
        return db
    monkeypatch.setattr(report, '_connect', connect)
    blocker = sqlite3.connect(store.db_path)
    if failure == 'run_busy':
        blocker.execute('BEGIN IMMEDIATE')
    checkpoint = health.checkpoint_once
    def release(**kwargs):
        assert writers and writers[0] in rollbacks
        with pytest.raises(sqlite3.ProgrammingError):
            writers[0].execute('SELECT 1')
        with sqlite3.connect(report.db_path, timeout=0) as observer:
            assert observer.execute('SELECT count(*) FROM report_sections').fetchone()[0] == 0
        blocker.rollback()
        return checkpoint(**kwargs)
    monkeypatch.setattr(health, 'checkpoint_once', release)
    try:
        with health_context(health):
            if failure == 'bad_identity':
                with pytest.raises(ReportGenerationError, match='frozen upload identity'):
                    report._publish_version(**payload)
            elif failure == 'commit_lost':
                with pytest.raises(sqlite3.OperationalError, match='acknowledgement lost'):
                    report._publish_version(**payload)
            else:
                assert report._publish_version(**payload)['status'] == 'published'
    finally:
        blocker.close()
    assert len(writers) == (2 if failure == 'run_busy' else 1)
    assert len(commits) == (0 if failure == 'bad_identity' else 1)
    assert len(reads) == 4 * len(writers)
    assert all(connection in writers and in_transaction for connection, in_transaction, _ in reads)
    for writer in writers:
        assert sum(connection is writer for connection, _, _ in reads) == 4
    # Only the original write attempts and the existing post-commit get_version read.
    assert len(opened) == len(writers) + (failure == 'run_busy')
    with sqlite3.connect(report.db_path) as db:
        assert db.execute('SELECT status FROM report_versions WHERE id=?',(version,)).fetchone()[0] == ('draft' if failure == 'bad_identity' else 'published')
        assert db.execute('SELECT count(*) FROM report_sections WHERE report_version_id=?',(version,)).fetchone()[0] == (0 if failure == 'bad_identity' else len(payload['sections']))


@pytest.mark.parametrize('method', ['get_source_snapshot', 'list_snapshot_payloads', 'load_immutable_snapshot'])
def test_snapshot_read_closes_only_owned_connections(upload_publication, monkeypatch, method):
    report, payload = upload_publication
    opened, closed = [], []
    class Connection(sqlite3.Connection):
        def close(self):
            closed.append(self)
            super().close()
    def connect():
        db = sqlite3.connect(report.db_path, factory=Connection)
        db.row_factory = sqlite3.Row
        opened.append(db)
        return db
    monkeypatch.setattr(report, '_connect', connect)
    read = getattr(report, method)
    assert read(payload['report_version_id']) is not None
    assert opened and opened == closed
    borrowed = connect()
    borrowed.execute('BEGIN IMMEDIATE')
    try:
        assert read(payload['report_version_id'], connection=borrowed) is not None
        assert borrowed.in_transaction and borrowed not in closed
        assert opened[-1] is borrowed
        assert borrowed.execute('SELECT 1').fetchone()[0] == 1
    finally:
        borrowed.rollback()
        borrowed.close()
