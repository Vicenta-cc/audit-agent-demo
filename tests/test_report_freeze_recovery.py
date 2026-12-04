import sqlite3
from unittest.mock import Mock

import pytest

from backend.reporting.errors import ReportGenerationError
from backend.reporting.integration_graph import IntegrationReportGraph
from backend.reporting.pass_graph import PassReportGraph
from tests.test_pass_report import seed_audit


@pytest.fixture
def freeze_case(tmp_path):
    source, store = seed_audit(tmp_path)
    graph = IntegrationReportGraph(source=source, store=store, checkpoint_path=tmp_path / 'checkpoints.sqlite3')
    state = store.create_generation('new-search-task', model='deterministic', prompt_version='test')
    yield graph, store, state
    graph.close()


def test_replayed_freeze_reuses_manifest_without_live_reads(freeze_case, monkeypatch):
    graph, store, state = freeze_case
    first = graph._freeze_source_snapshot(state)
    graph._snapshots.clear()
    graph._active_version_by_task.clear()
    monkeypatch.setattr('backend.reporting.integration_graph.build_immutable_snapshot', Mock(side_effect=AssertionError('live read')))
    monkeypatch.setattr(graph.report_source, 'task_status', Mock(side_effect=AssertionError('live status')), raising=False)
    assert graph._freeze_source_snapshot(state) == first
    assert graph._snapshot_for_task(state['task_id']).snapshot_hash == first['source_snapshot']['snapshot_hash']


def test_payload_failure_rolls_back_manifest_and_cache_then_retries(freeze_case):
    graph, store, state = freeze_case
    with sqlite3.connect(store.db_path) as connection:
        connection.execute("CREATE TRIGGER reject_snapshot BEFORE INSERT ON report_snapshot_findings BEGIN SELECT RAISE(ABORT, 'payload failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='payload failure'):
        graph._freeze_source_snapshot(state)
    assert store.get_source_snapshot(state['report_version_id']) is None
    assert store.get_version(state['report_version_id'])['source_snapshot_id'] is None
    assert store.list_snapshot_payloads(state['report_version_id']) == {'posts': [], 'findings': [], 'evidence': []}
    assert graph._snapshots == {}
    assert graph._active_version_by_task == {}
    with sqlite3.connect(store.db_path) as connection:
        connection.execute('DROP TRIGGER reject_snapshot')
    graph._freeze_source_snapshot(state)
    assert store.load_immutable_snapshot(state['report_version_id']).task_id == state['task_id']


@pytest.mark.parametrize('damage', ['payload', 'missing_payload', 'task', 'run'])
def test_replayed_freeze_fails_closed(freeze_case, monkeypatch, damage):
    graph, store, state = freeze_case
    graph._freeze_source_snapshot(state)
    graph._snapshots.clear()
    graph._active_version_by_task.clear()
    with sqlite3.connect(store.db_path) as connection:
        if damage == 'payload':
            connection.execute('DROP TRIGGER report_snapshot_posts_no_update')
            connection.execute("UPDATE report_snapshot_posts SET payload_json = '{}'")
        elif damage == 'missing_payload':
            connection.execute('DROP TRIGGER report_snapshot_findings_no_delete')
            connection.execute('DELETE FROM report_snapshot_findings')
        elif damage == 'task':
            state = {**state, 'task_id': 'another-task'}
        else:
            state = {**state, 'run_id': 'another-run'}
    monkeypatch.setattr('backend.reporting.integration_graph.build_immutable_snapshot', Mock(side_effect=AssertionError('live read')))
    with pytest.raises(ReportGenerationError):
        graph._freeze_source_snapshot(state)
    assert graph._snapshots == {}
    assert graph._active_version_by_task == {}


def test_platform_graph_resumes_after_freeze_before_checkpoint(tmp_path, monkeypatch):
    source, store = seed_audit(tmp_path)
    checkpoints = tmp_path / 'checkpoints.sqlite3'

    class CrashAfterFreeze(PassReportGraph):
        def _freeze_source_snapshot(self, state):
            super()._freeze_source_snapshot(state)
            raise RuntimeError('before checkpoint')

    graph = CrashAfterFreeze(source=source, store=store, checkpoint_path=checkpoints)
    try:
        with pytest.raises(RuntimeError, match='before checkpoint'):
            graph.generate('new-search-task')
    finally:
        graph.close()
    with sqlite3.connect(store.db_path) as connection:
        run_id, version_id = connection.execute('SELECT id, report_version_id FROM report_generation_runs').fetchone()
    original = store.get_source_snapshot(version_id)
    payloads = store.list_snapshot_payloads(version_id)
    monkeypatch.setattr('backend.reporting.integration_graph.build_immutable_snapshot', Mock(side_effect=AssertionError('live read')))
    resumed = PassReportGraph(source=source, store=store, checkpoint_path=checkpoints)
    try:
        result = resumed.resume(run_id)
    finally:
        resumed.close()
    assert result.report_version_id == version_id
    assert store.get_version(version_id)['status'] == 'published'
    assert store.get_source_snapshot(version_id) == original
    assert store.list_snapshot_payloads(version_id) == payloads
