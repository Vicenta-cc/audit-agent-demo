"""Provider persistence is not a model failure or permission to replay a call."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from pydantic import BaseModel

from backend.reporting.errors import ReportModelError, ReportPersistenceError
from backend.reporting.graph import ReportGenerationGraph
from backend.reporting.integration_graph import IntegrationReportGraph
from backend.reporting.qwen_report_client import QwenReportClient
from backend.reporting.store import ReportStore
from tests.test_execution_heartbeat_continuity import store


class Output(BaseModel):
    value: str


@pytest.mark.parametrize('provider_outcome', ['success', 'malformed', 'truncated', 'timeout', 'http'])
def test_exchange_failure_does_not_repair_or_record_model_failure(monkeypatch, provider_outcome):
    response = Mock(ok=provider_outcome != 'http', status_code=503 if provider_outcome == 'http' else 200, text='body')
    response.json.return_value = {'choices': [{'message': {'content': '{' if provider_outcome == 'malformed' else '{"value":"ok"}'}, 'finish_reason': 'length' if provider_outcome == 'truncated' else 'stop'}]}
    post = Mock(return_value=response)
    if provider_outcome == 'timeout':
        post.side_effect = requests.Timeout('offline timeout')
    monkeypatch.setattr('backend.reporting.qwen_report_client.requests.post', post)
    graph = IntegrationReportGraph.__new__(IntegrationReportGraph)
    graph._execution_health = None
    graph._active_version_by_task = {}
    graph.model_client = QwenReportClient(api_key='offline-test')
    graph.store = Mock()
    graph.store.get_successful_model_step.return_value = None
    failure = sqlite3.OperationalError('exchange storage failed')
    graph.store.save_provider_exchange.side_effect = failure
    state = dict(run_id='run', report_version_id='version', task_id='task', prompt_version='prompt', model='model')
    graph._on_generation_created(state)
    def step(state):
        return graph._model_step(state=state, node_name='node', section_id='', messages=[], response_model=Output, semantic_validator=lambda output: ['would repair'])
    with pytest.raises(ReportPersistenceError) as raised:
        graph._wrap_node('node', step)(state)
    assert raised.value.__cause__ is failure
    assert post.call_count == 1
    assert graph.store.save_provider_exchange.call_count == 1
    graph.store.save_model_step.assert_not_called()
    assert graph.store.record_run_event.call_args_list == [(("run", "node", "started"), {})]
    assert graph.store.update_run.call_count == 1


def test_actual_model_failure_retains_failed_step(monkeypatch):
    graph = ReportGenerationGraph.__new__(ReportGenerationGraph)
    graph._execution_health = None
    graph.model_client = Mock()
    failure = ReportModelError('timeout', 'offline timeout', retryable=True)
    graph.model_client.generate_structured.side_effect = failure
    graph.store = Mock()
    graph.store.get_successful_model_step.return_value = None
    with pytest.raises(ReportModelError) as raised:
        graph._model_step(state=dict(run_id='run', report_version_id='version', prompt_version='prompt', model='model'), node_name='node', section_id='', messages=[], response_model=Output, semantic_validator=lambda output: [])
    assert raised.value is failure
    assert graph.store.save_model_step.call_args.kwargs['status'] == 'failed'
    assert graph.store.save_model_step.call_args.kwargs['error'] is failure


@pytest.mark.parametrize('method', ['generate', 'resume'])
def test_persistence_error_escapes_graph_without_recoverable_write(method):
    graph = ReportGenerationGraph.__new__(ReportGenerationGraph)
    graph._execution_health = None
    graph.model_client = SimpleNamespace(model='model', prompt_version='prompt')
    graph.store = Mock()
    generation = dict(run_id='run', id='run', report_version_id='version', task_id='task', status='running')
    graph.store.create_generation.return_value = generation
    graph.store.get_run.return_value = generation
    failure = ReportPersistenceError('storage failed')
    graph.app = Mock()
    graph.app.invoke.side_effect = failure
    with pytest.raises(ReportPersistenceError) as raised:
        getattr(graph, method)('task' if method == 'generate' else 'run')
    assert raised.value is failure
    assert not any(call.kwargs.get('status') == 'recoverable' for call in graph.store.update_run.call_args_list)


def test_report_connect_setup_failure_closes_without_retry(tmp_path, monkeypatch):
    report = ReportStore(tmp_path / 'report.sqlite3')
    connection = Mock()
    failure = sqlite3.OperationalError('setup busy')
    failure.sqlite_errorcode = sqlite3.SQLITE_BUSY
    connection.execute.side_effect = failure
    connect = Mock(return_value=connection)
    monkeypatch.setattr('backend.reporting.store.sqlite3.connect', connect)
    with pytest.raises(sqlite3.OperationalError) as raised:
        report.create_generation('task', model='model', prompt_version='prompt')
    assert raised.value is failure
    connect.assert_called_once()
    connection.close.assert_called_once()
    connection.commit.assert_not_called()


def test_worker_reconciles_storage_failure_without_provider_replay():
    from backend.investigation_creation.worker import InvestigationWorker
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker.store = Mock()
    worker.store.owns_claim.return_value = True
    worker.store.get_report_binding.return_value = SimpleNamespace(r31_run_id='report-run')
    worker.report_adapter = Mock()
    worker.report_adapter.find_published.return_value = None
    run = SimpleNamespace(id='run', claim_token='claim', job_id='job')
    failure = ReportPersistenceError('storage failed')
    result = worker._recover_report_exception(run, failure)
    assert result is worker.store.mark_interrupted.return_value
    assert worker.store.mark_interrupted.call_args.kwargs['error_code'] == 'report_generation_result_unknown'
    worker.report_adapter.generate.assert_not_called()


def test_exchange_commit_lost_ack_keeps_one_exchange_and_no_model_failure(tmp_path, monkeypatch):
    from backend.investigation_creation.execution_health import FencedConnection
    report = ReportStore(tmp_path / 'report.sqlite3')
    generation = report.create_generation('task', model='model', prompt_version='prompt')
    graph = IntegrationReportGraph.__new__(IntegrationReportGraph)
    graph._execution_health = None
    graph._active_version_by_task = {}
    graph.store = report
    graph.model_client = QwenReportClient(api_key='offline-test')
    graph._on_generation_created(generation)
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {'choices': [{'message': {'content': '{"value":"ok"}'}, 'finish_reason': 'stop'}]}
    post = Mock(return_value=response)
    monkeypatch.setattr('backend.reporting.qwen_report_client.requests.post', post)
    commit = FencedConnection.commit
    lost = []
    def unknown(connection):
        result = commit(connection)
        lost.append(True)
        error = sqlite3.OperationalError('offline commit acknowledgement lost')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error
    monkeypatch.setattr(FencedConnection, 'commit', unknown)
    with pytest.raises(ReportPersistenceError):
        graph._model_step(state=generation, node_name='node', section_id='', messages=[], response_model=Output, semantic_validator=lambda output: [])
    assert lost == [True] and post.call_count == 1
    assert len(report.list_provider_exchanges(generation['report_version_id'])) == 1
    assert report.list_model_steps(generation['report_version_id']) == []


@pytest.mark.parametrize('boundary', ['exchange', 'provider', 'health_after_provider', 'node', 'generate', 'resume'])
@pytest.mark.parametrize('control', ['lease', 'admission', 'budget', 'cancel'])
def test_control_errors_keep_identity_without_failure_writes(boundary, control):
    from backend.investigation_creation.errors import LeaseLostError
    from backend.task_admission.store import AdmissionError
    from backend.audit_agent.collection_wait import RecoveryWaitExhausted
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    from backend.reporting.contracts import ModelStepResult
    errors = {'lease': LeaseLostError('lost'), 'admission': AdmissionError('stopped'),
              'budget': RecoveryWaitExhausted(), 'cancel': RecoveryDeferred('user_stopped')}
    failure = errors[control]
    graph = ReportGenerationGraph.__new__(ReportGenerationGraph)
    graph._execution_health = None
    graph.store = Mock()
    graph.store.get_successful_model_step.return_value = None
    graph.model_client = Mock(model='model', prompt_version='prompt')
    state = dict(run_id='run', report_version_id='version', task_id='task',
                 prompt_version='prompt', model='model', status='running')
    graph.store.create_generation.return_value = state
    graph.store.get_run.return_value = state
    def fail(*args, **kwargs):
        raise failure
    def step():
        return graph._model_step(state=state, node_name='node', section_id='', messages=[],
                                response_model=Output, semantic_validator=lambda output: [])
    if boundary == 'exchange':
        client = QwenReportClient(api_key='offline-test', exchange_recorder=fail)
        action = lambda: client._record_exchange({}, {}, 'provider_returned', {})
    elif boundary in {'provider', 'health_after_provider'}:
        if boundary == 'provider':
            graph.model_client.generate_structured.side_effect = failure
        else:
            graph.model_client.generate_structured.return_value = ModelStepResult(output={'value': 'ok'}, model='model', usage={})
            graph._check_execution_health = Mock(side_effect=[None, failure])
        action = step
    elif boundary == 'node':
        action = lambda: graph._wrap_node('node', fail)(state)
    else:
        graph.app = Mock()
        graph.app.invoke.side_effect = failure
        action = lambda: getattr(graph, boundary)('task' if boundary == 'generate' else 'run')
    with pytest.raises(type(failure)) as caught:
        action()
    assert caught.value is failure
    graph.store.save_model_step.assert_not_called()
    assert not any(call.args[2] == 'failed' for call in graph.store.record_run_event.call_args_list)
    assert not any(call.kwargs.get('status') == 'recoverable' for call in graph.store.update_run.call_args_list)


@pytest.mark.parametrize('boundary', ['save_provider_exchange', 'save_model_step', 'record_run_event'])
@pytest.mark.parametrize('fault', ['busy', 'commit_lost'])
def test_native_persistence_fault_never_repeats_provider(store, tmp_path, monkeypatch, boundary, fault):
    from backend.investigation_creation.execution_health import FencedConnection, health_context
    from backend.investigation_creation.worker import _LeaseHeartbeat
    from backend.domain.identity import stable_hash
    report = ReportStore(tmp_path / 'report.sqlite3')
    state = report.create_generation('task', model='model', prompt_version='prompt')
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30, lease_timeout_seconds=3)
    graph = IntegrationReportGraph.__new__(IntegrationReportGraph)
    graph._execution_health = health
    graph._active_version_by_task = {}
    graph.store = report
    graph.model_client = QwenReportClient(api_key='offline-test')
    graph._on_generation_created(state)
    calls = []
    def post(*args, **kwargs):
        calls.append(stable_hash(kwargs['json']))
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': '{"value":"ok"}'}, 'finish_reason': 'stop'}]}
        return response
    monkeypatch.setattr('backend.reporting.qwen_report_client.requests.post', post)
    armed = False
    connections, sql, lost, busy_errors = [], [], [], []
    class Connection(FencedConnection):
        def execute(self, *args, **kwargs):
            try:
                return super().execute(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                busy_errors.append(exc.sqlite_errorcode)
                raise

        def commit(self):
            super().commit()
            if armed and fault == 'commit_lost':
                lost.append(True)
                raise sqlite3.OperationalError('commit acknowledgement lost')
    def connect():
        db = sqlite3.connect(report.db_path, factory=Connection, timeout=0)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        db.set_trace_callback(sql.append)
        connections.append(db)
        return db
    monkeypatch.setattr(report, '_connect', connect)
    blocker = sqlite3.connect(report.db_path, timeout=0)
    original = getattr(report, boundary)
    def persist(*args, **kwargs):
        nonlocal armed
        armed = True
        if fault == 'busy':
            blocker.execute('BEGIN IMMEDIATE')
        try:
            return original(*args, **kwargs)
        finally:
            armed = False
    monkeypatch.setattr(report, boundary, persist)
    checkpoint = health.checkpoint_once
    retries = []
    def release(**kwargs):
        if armed and fault == 'busy':
            for db in connections[-1:]:
                with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                    db.execute('SELECT 1')
            # BEGIN was refused, so the failed attempt made no SQL changes.
            tables = {'save_provider_exchange': 'report_provider_exchanges',
                      'save_model_step': 'report_model_steps', 'record_run_event': 'report_run_events'}
            assert blocker.execute(f'SELECT count(*) FROM {tables[boundary]}').fetchone()[0] == 0
            blocker.rollback()
            retries.append(True)
        return checkpoint(**kwargs)
    monkeypatch.setattr(health, 'checkpoint_once', release)
    try:
        with health_context(health):
            if fault == 'commit_lost':
                with pytest.raises((ReportPersistenceError, sqlite3.OperationalError)):
                    graph._model_step(state=state, node_name='node', section_id='', messages=[], response_model=Output, semantic_validator=lambda output: [])
            else:
                result = graph._model_step(state=state, node_name='node', section_id='', messages=[], response_model=Output, semantic_validator=lambda output: [])
                assert result.output == {'value': 'ok'}
    finally:
        blocker.close()
    assert len(calls) == 1 and len(set(calls)) == 1
    steps = report.list_model_steps(state['report_version_id'])
    assert all(step['status'] == 'succeeded' for step in steps)
    assert len(steps) == (0 if fault == 'commit_lost' and boundary == 'save_provider_exchange' else 1)
    assert len(report.list_provider_exchanges(state['report_version_id'])) == 1
    if fault == 'busy':
        assert retries == [True] and busy_errors == [sqlite3.SQLITE_BUSY]
        assert sql.count('COMMIT') == 3
    else:
        assert lost == [True]
