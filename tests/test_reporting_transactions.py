"""Report SQL boundaries recover a closed Run-fence conflict without duplicate writes."""
import sqlite3

import pytest

from backend.investigation_creation.execution_health import FencedConnection, health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from backend.reporting.store import ReportStore
from tests.test_execution_heartbeat_continuity import store


@pytest.mark.parametrize('operation', [
    'generation', 'snapshot', 'payloads', 'exchange', 'run', 'event', 'model',
    'findings', 'publish',
])
def test_report_write_retries_only_transaction_and_commits_once(store, tmp_path, monkeypatch, operation):
    report = ReportStore(tmp_path / 'reports.sqlite3')
    generation = report.create_generation('task', model='model', prompt_version='prompt')
    version = generation['report_version_id']
    run = generation['run_id']
    snapshot = dict(snapshot_id='snapshot', report_version_id=version, task_id='task',
                    task_status='completed', source_hash='source', finding_ids=[], evidence_ids=[],
                    data_quality_warnings=[], statistic_inputs={}, generated_at='now', snapshot_hash='hash')
    if operation == 'publish':
        report.save_source_snapshot(snapshot)
    actions = {
        'generation': lambda: report.create_generation('task', model='model', prompt_version='prompt'),
        'snapshot': lambda: report.save_source_snapshot(snapshot),
        'payloads': lambda: report.save_snapshot_payloads(version, posts=[dict(ref='p', canonical_key='p', revision=1, payload={}, payload_hash='h')], findings=[], evidence=[]),
        'exchange': lambda: report.save_provider_exchange(report_version_id=version, request={}, response={}, status='success'),
        'run': lambda: report.update_run(run, status='completed'),
        'event': lambda: report.record_run_event(run, 'node', 'done'),
        'model': lambda: report.save_model_step(fingerprint='fingerprint', report_version_id=version, node_name='node', section_id='', prompt_version='prompt', input_hash='input', model='model', status='succeeded'),
        'findings': lambda: report.save_investigation_findings(version, [dict(finding_ref='f', display_ordinal=1, title='title', statement='statement')]),
        'publish': lambda: report._publish_version(report_version_id=version, title='title', body_markdown='body', body_json={}, sections=[], citation_details={}),
    }
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30, lease_timeout_seconds=3)
    connections, trace = [], []
    def connect():
        db = sqlite3.connect(report.db_path, factory=FencedConnection)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        db.set_trace_callback(trace.append)
        connections.append(db)
        return db
    monkeypatch.setattr(report, '_connect', connect)
    blocker = sqlite3.connect(store.db_path, timeout=0)
    blocker.execute('BEGIN IMMEDIATE')
    checkpoint = health.checkpoint_once
    checks = []
    def release_and_verify(**kwargs):
        for db in connections[-1:]:
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                db.execute('SELECT 1')
        # The first attempt must have rolled back before ownership retry.
        with sqlite3.connect(report.db_path, timeout=0) as probe:
            probe.execute('BEGIN IMMEDIATE')
        checks.append(True)
        blocker.rollback()
        return checkpoint(**kwargs)
    monkeypatch.setattr(health, 'checkpoint_once', release_and_verify)
    try:
        with health_context(health):
            result = actions[operation]()
    finally:
        blocker.close()
    assert checks == [True]
    assert trace.count('ROLLBACK') == 1
    assert trace.count('COMMIT') == 1
    with sqlite3.connect(report.db_path) as db:
        tables = {'snapshot': 'report_source_snapshots', 'payloads': 'report_snapshot_posts',
                  'exchange': 'report_provider_exchanges', 'event': 'report_run_events',
                  'model': 'report_model_steps', 'findings': 'report_investigation_findings'}
        if operation in tables:
            assert db.execute(f'SELECT count(*) FROM {tables[operation]}').fetchone()[0] == 1
        elif operation == 'generation':
            assert result['version_number'] == 2
            assert db.execute('SELECT count(*) FROM report_versions').fetchone()[0] == 2
            assert db.execute('SELECT count(*) FROM report_generation_runs').fetchone()[0] == 2
        elif operation == 'run':
            assert db.execute('SELECT status FROM report_generation_runs').fetchone()[0] == 'completed'
        else:
            assert result['status'] == 'published'
            assert db.execute('SELECT status FROM report_versions').fetchone()[0] == 'published'


def test_generation_commit_lost_never_creates_second_generation(store, tmp_path, monkeypatch):
    report = ReportStore(tmp_path/'reports.sqlite3')
    commits = []
    class LostCommit(FencedConnection):
        def commit(self):
            super().commit()
            commits.append(1)
            raise sqlite3.OperationalError('generation commit acknowledgement lost')
    def connect():
        db = sqlite3.connect(report.db_path, factory=LostCommit)
        db.row_factory = sqlite3.Row
        return db
    monkeypatch.setattr(report, '_connect', connect)
    with health_context(_LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)), pytest.raises(sqlite3.OperationalError, match='acknowledgement lost'):
        report.create_generation('task', model='model', prompt_version='prompt')
    assert commits == [1]
    with sqlite3.connect(report.db_path) as db:
        assert db.execute('SELECT count(*) FROM report_versions').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM report_generation_runs').fetchone()[0] == 1
