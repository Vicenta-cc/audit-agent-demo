"""Real SqliteSaver boundaries: no provider or graph replay after uncertainty."""
from collections import Counter
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from backend.domain.identity import stable_hash
from backend.reporting.graph import ReportGenerationGraph
from backend.reporting.runtime import R31ReportRuntime
from backend.reporting.unified_graph import UnifiedAuditReportGraph
from backend.investigation_creation.adapters import R31ReportAdapter
from backend.investigation_creation.contracts import RunStatus
import test_report_graph
from test_pass_report import seed_audit
from test_task_admission import stack, make_run, worker_for, FakeExecutionAdapter


class CheckpointFault:
    """Target a serialized node output, not whichever background write runs next."""
    def __init__(self, monkeypatch, path, store, node, mode):
        self.path, self.store, self.node, self.mode = Path(path), store, node, mode
        self.hits, self.errors, self.closed = [], [], []
        self.local = threading.local()
        self.connect = sqlite3.connect
        original_put = SqliteSaver.put
        fault = self

        class Cursor(sqlite3.Cursor):
            def execute(self, sql, *args, **kwargs):
                hit = getattr(fault.local, 'hit', None)
                if hit and sql.lstrip().upper().startswith('INSERT'):
                    fault.local.acquire_writer()
                    hit['write_sql'] = sql.strip().splitlines()[0]
                    hit['write_started_at'] = time.monotonic()
                    fault.local.write_started.set()
                return super().execute(sql, *args, **kwargs)

        class Connection(sqlite3.Connection):
            def cursor(self, *args, **kwargs):
                kwargs['factory'] = Cursor
                return super().cursor(*args, **kwargs)

            def commit(self):
                super().commit()
                hit = getattr(fault.local, 'hit', None)
                if hit and mode == 'commit_ack':
                    with fault.connect(path) as reader:
                        hit['committed_checkpoint'] = reader.execute(
                            'SELECT checkpoint_id FROM checkpoints WHERE checkpoint_id=?',
                            (hit['checkpoint_id'],)).fetchone()[0]
                    error = sqlite3.OperationalError('checkpoint commit acknowledgement lost')
                    fault.errors.append(error)
                    raise error

            def close(self):
                fault.closed.append(threading.get_ident())
                return super().close()

        def connect(database, *args, **kwargs):
            if Path(database) == fault.path:
                kwargs['factory'] = Connection
                if mode == 'busy':
                    kwargs['timeout'] = 0
            return fault.connect(database, *args, **kwargs)

        def put(saver, config, checkpoint, metadata, new_versions):
            values = checkpoint.get('channel_values', {})
            if values.get('current_node') != node or fault.hits:
                return original_put(saver, config, checkpoint, metadata, new_versions)
            version = values['report_version_id']
            steps = store.list_model_steps(version)
            hit = dict(operation='put', node=node, thread=threading.get_ident(),
                checkpoint_id=checkpoint['id'], run_id=values['run_id'], version=version,
                version_status=store.get_version(version)['status'],
                saved_fingerprints=[s['fingerprint'] for s in steps if s['status'] == 'succeeded'],
                busy_timeout=saver.conn.execute('PRAGMA busy_timeout').fetchone()[0])
            fault.hits.append(hit)
            if node == 'plan_outline':
                assert hit['saved_fingerprints']
            else:
                assert hit['version_status'] == 'published'
            blocker = None
            release = threading.Event()
            write_started = threading.Event()
            unlocked = threading.Event()
            thread = None
            def acquire_writer():
                nonlocal blocker, thread
                if mode not in ('short_lock', 'busy') or blocker is not None:
                    return
                # SqliteSaver already owns its mutex here: a different background
                # put_writes cannot accidentally consume the injected contention.
                blocker = fault.connect(path, check_same_thread=False, timeout=5)
                blocker.execute('BEGIN IMMEDIATE')
                hit['writer_in_transaction'] = blocker.in_transaction
                if mode == 'short_lock':
                    def unlock():
                        # This delay models a short writer transaction, not a retry.
                        assert write_started.wait(2)
                        release.wait(0.05)
                        blocker.rollback()
                        hit['writer_released_at'] = time.monotonic()
                        unlocked.set()
                    thread = threading.Thread(target=unlock)
                    thread.start()
            fault.local.hit = hit
            fault.local.write_started = write_started
            fault.local.acquire_writer = acquire_writer
            try:
                return original_put(saver, config, checkpoint, metadata, new_versions)
            except sqlite3.OperationalError as error:
                if error not in fault.errors:
                    fault.errors.append(error)
                hit['sqlite_errorcode'] = getattr(error, 'sqlite_errorcode', None)
                raise
            finally:
                fault.local.hit = None
                if thread:
                    release.set()
                    thread.join(2)
                    assert unlocked.is_set()
                    hit['writer_released'] = True
                if blocker:
                    blocker.rollback()
                    blocker.close()
                with fault.connect(path) as reader:
                    hit['checkpoint_present'] = reader.execute(
                        'SELECT COUNT(*) FROM checkpoints WHERE checkpoint_id=?',
                        (checkpoint['id'],)).fetchone()[0]
                print('CHECKPOINT_EVIDENCE ' + json.dumps(hit, sort_keys=True))

        monkeypatch.setattr(sqlite3, 'connect', connect)
        monkeypatch.setattr(SqliteSaver, 'put', put)

    def assert_boundary(self):
        assert len(self.hits) == 1
        hit = self.hits[0]
        assert hit['thread'] != threading.get_ident()  # LangGraph background saver
        if self.mode == 'short_lock':
            assert hit['busy_timeout'] > 50
            assert hit['writer_released'] and hit['checkpoint_present'] == 1
            assert hit['write_started_at'] < hit['writer_released_at']
            assert hit['write_sql'].startswith('INSERT')
            assert not self.errors
        elif self.mode == 'busy':
            assert hit['busy_timeout'] == 0 and hit['checkpoint_present'] == 0
            assert self.errors[0].sqlite_errorcode & 255 == sqlite3.SQLITE_BUSY
        else:
            assert hit['checkpoint_present'] == 1
            assert hit['committed_checkpoint'] == hit['checkpoint_id']
        assert self.closed


@pytest.mark.parametrize('mode', ['short_lock', 'busy', 'commit_ack'])
def test_provider_success_checkpoint_never_replays_model(monkeypatch, mode):
    fixture = test_report_graph.ReportGraphTest('test_fixed_graph_publishes_traceable_version')
    fixture.setUp()
    fixture.checkpoint_path = fixture.fixture.root / 'report_checkpoints.sqlite3'
    fault = CheckpointFault(monkeypatch, fixture.checkpoint_path, fixture.store, 'plan_outline', mode)
    provider_inputs, provider_fingerprints = Counter(), Counter()
    active_step = threading.local()
    original = fixture.model.generate_structured
    def provider(**kwargs):
        provider_inputs[stable_hash(kwargs['messages'])] += 1
        provider_fingerprints[active_step.fingerprint] += 1
        return original(**kwargs)
    monkeypatch.setattr(fixture.model, 'generate_structured', provider)
    graph = fixture._graph()
    model_step = graph._model_step
    def tracked_step(**kwargs):
        state = kwargs['state']
        active_step.fingerprint = stable_hash(dict(
            report_version_id=state['report_version_id'], node_name=kwargs['node_name'],
            section_id=kwargs['section_id'], prompt_version=state['prompt_version'],
            input_hash=stable_hash(kwargs['messages']), model=state['model']))
        return model_step(**kwargs)
    monkeypatch.setattr(graph, '_model_step', tracked_step)
    invokes = []
    invoke = graph.app.invoke
    monkeypatch.setattr(graph.app, 'invoke', lambda *a, **kw: (invokes.append(a[0]), invoke(*a, **kw))[1])
    try:
        if mode == 'short_lock':
            assert graph.generate(fixture.fixture.task_id).status == 'published'
        else:
            with pytest.raises(sqlite3.OperationalError) as caught:
                graph.generate(fixture.fixture.task_id)
            assert caught.value is fault.errors[0]
        hit = fault.hits[0]
        steps = fixture.store.list_model_steps(hit['version'])
        assert any(s['node_name'] == 'plan_outline' and s['status'] == 'succeeded' for s in steps)
        assert provider_inputs and max(provider_inputs.values()) == 1
        assert provider_fingerprints and max(provider_fingerprints.values()) == 1
        assert all(provider_fingerprints[s['fingerprint']] == 1 for s in steps if s['status'] == 'succeeded')
        # Link actual provider calls to the persisted fingerprints, rather than cache hits.
        assert all(provider_inputs[s['input_hash']] == 1 for s in steps if s['status'] == 'succeeded')
        assert len(invokes) == 1 and invokes[0] is not None
        assert not any(e['event'] == 'model_step_reused' for e in fixture.store.list_run_events(hit['run_id']))
        print('PROVIDER_FINGERPRINT_COUNTS ' + json.dumps(dict(provider_fingerprints)))
    finally:
        fixture.doCleanups()
    fault.assert_boundary()


@pytest.fixture
def product(stack, tmp_path, monkeypatch):
    creation, _, (owner, _) = stack
    source, reports = seed_audit(tmp_path)
    run = make_run(creation, owner, 'checkpoint-product', platform='dy')
    execution = FakeExecutionAdapter()
    monkeypatch.setattr(execution, 'job_id_for_run', lambda run_id: 'new-search-task')
    runtime = R31ReportRuntime(reports)
    graphs, invokes = [], []
    provider = Mock()
    provider.generate_structured.side_effect = AssertionError('Unified must use no provider')
    factory = runtime.generation_graph
    def graph_factory(**kwargs):
        kwargs.update(source=source, model_client=provider, checkpoint_path=tmp_path / 'report_checkpoints.sqlite3')
        graph = factory(**kwargs)
        assert isinstance(graph, UnifiedAuditReportGraph)
        graphs.append(graph)
        invoke = graph.app.invoke
        def counted(*args, **kw):
            invokes.append(args[0])
            return invoke(*args, **kw)
        monkeypatch.setattr(graph.app, 'invoke', counted)
        return graph
    monkeypatch.setattr(runtime, 'generation_graph', graph_factory)
    adapter = R31ReportAdapter(store=reports, runtime=runtime)
    worker = worker_for(creation, execution, adapter)
    return SimpleNamespace(creation=creation, reports=reports, run=run, execution=execution,
        runtime=runtime, adapter=adapter, worker=worker, graphs=graphs, invokes=invokes,
        provider=provider, checkpoint=tmp_path / 'report_checkpoints.sqlite3')


@pytest.mark.parametrize('mode', ['short_lock', 'busy', 'commit_ack'])
def test_product_published_checkpoint_finishes_exact_version_without_replay(product, monkeypatch, mode):
    p = product
    fault = CheckpointFault(monkeypatch, p.checkpoint, p.reports, 'publish_report_version', mode)
    published = []
    publish = p.reports.publish_version
    def counted(**kwargs):
        result = publish(**kwargs)
        published.append(kwargs['report_version_id'])
        return result
    monkeypatch.setattr(p.reports, 'publish_version', counted)
    outcome = p.worker.run_once()
    assert outcome.status == RunStatus.PUBLISHED
    binding = p.creation.get_report_binding(p.run.id)
    assert published == [binding.report_version_id]
    assert outcome.report_version_id == binding.report_version_id == fault.hits[0]['version']
    assert binding.r31_run_id == fault.hits[0]['run_id']
    assert p.creation.admission.for_task(p.run.id)['state'] == 'SUCCEEDED'
    sessions = p.worker.session_adapter.calls
    p.worker.run_once()
    assert len(p.graphs) == len(p.invokes) == p.execution.pipeline_calls == 1
    assert p.invokes[0] is not None
    assert p.worker.session_adapter.calls == sessions == 1
    assert published == [binding.report_version_id]
    p.provider.generate_structured.assert_not_called()
    fault.assert_boundary()
