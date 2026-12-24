"""Execute each real per-subject block with deterministic model/storage outcomes.

Extraction avoids crawler/thread setup while retaining the production try/except,
claim, publication order and continue behavior. Whole-task coverage lives in the
transaction business continuity suite.
"""
import ast
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from backend.investigation_creation.errors import InvestigationCreationError
from backend.audit_agent.collection_wait import RecoveryWaitExhausted
from backend.audit_agent.analysis_errors import AnalysisPersistenceError


@pytest.fixture(params=['analyze_stream_ref', 'analyze_stream_batch', 'batch', '_resume_pending_analysis'])
def subject_block(request):
    source = Path(__file__).parents[1] / 'backend/audit_agent/pipeline.py'
    tree = ast.parse(source.read_text())
    scope = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                 and n.name == (request.param if request.param != 'batch' else 'run'))
    def calls(node, name):
        return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr == name for n in ast.walk(node))
    loops = [n for n in ast.walk(scope) if isinstance(n, ast.For)
             and any(calls(statement, '_analyze_subject') for statement in n.body)]
    if request.param == 'batch':
        loop = next(n for n in loops if isinstance(n.target, ast.Tuple)
                    and any(isinstance(v, ast.Name) and v.id == 'idx' for v in n.target.elts))
    else:
        loop = min(loops, key=lambda n: n.end_lineno - n.lineno)
    # Start after input/filter preparation, at claim or its guarding if.
    start = next(i for i, n in enumerate(loop.body)
                 if calls(n, 'claim_content_for_analysis'))
    end = next(i for i, n in enumerate(loop.body) if calls(n, 'mark_content_status'))
    body = loop.body[start:end + 1]
    module = ast.Module(body=[ast.For(target=ast.Name(id='_', ctx=ast.Store()),
        iter=ast.List(elts=[ast.Constant(1)], ctx=ast.Load()), body=body, orelse=[])], type_ignores=[])
    return compile(ast.fix_missing_locations(module), str(source), 'exec')


@pytest.mark.parametrize('failure', [None, 'model', 'json', 'result', 'status', 'lease', 'admission', 'budget', 'storage', 'cancel'])
def test_successful_model_is_not_reclassified_or_repeated(subject_block, failure, tmp_path):
    from backend.investigation_creation.errors import LeaseLostError
    from backend.task_admission.store import AdmissionError
    controls = {'lease': LeaseLostError('lost'), 'admission': AdmissionError('stopped'),
                'budget': RecoveryWaitExhausted(), 'storage': AnalysisPersistenceError('storage failed'), 'cancel': InterruptedError('cancelled')}
    error = controls.get(failure, OSError('isolated injected storage failure'))
    def step(name, value=None):
        return Mock(side_effect=error if failure == name or (failure in controls and name == 'model') else None, return_value=value)
    pipeline = SimpleNamespace(job_id='task',
        ingestion=SimpleNamespace(claim_content_for_analysis=Mock(return_value=True),
                                  mark_content_status=step('status')),
        _begin_subject_audit=Mock(), _analyze_subject=step('model', {'note_id': 'one'}),
        _assert_authoritative_provider_healthy=Mock(),
        _write_result_json=step('json', tmp_path / 'result.json'),
        _persist_audit_result=step('result', {'id': 1, 'note_id': 'one'}),
        _record_subject_failure=Mock())
    env = dict(AnalysisPersistenceError=AnalysisPersistenceError, InvestigationCreationError=InvestigationCreationError, RecoveryWaitExhausted=RecoveryWaitExhausted, self=pipeline, subject=SimpleNamespace(note_id='one'), subject_key='one',
        ref={}, subject_ref={}, request=SimpleNamespace(platform='dy'),
        output=SimpleNamespace(platform='dy'), platform='dy', analyze_limit=1,
        wait_if_analysis_paused=lambda: True, analysis_can_continue=lambda: True,
        _analysis_lock_for=lambda _: nullcontext(), results=[], analyzed_ids=set(),
        job_store=SimpleNamespace(update=Mock(), log=Mock()), CollectionRouteError=type('RouteError', (Exception,), {}),
        defer_stream_subject=Mock())
    if failure in controls:
        with pytest.raises(type(error)) as caught:
            exec(subject_block, env)
        assert caught.value is error
        pipeline._record_subject_failure.assert_not_called()
    elif failure in {'json', 'result', 'status'}:
        with pytest.raises(OSError, match='isolated injected'):
            exec(subject_block, env)
        pipeline._record_subject_failure.assert_not_called()
    else:
        exec(subject_block, env)
        assert pipeline._record_subject_failure.call_count == (failure == 'model')
    pipeline._analyze_subject.assert_called_once()
    if failure == 'model':
        pipeline._write_result_json.assert_not_called()
        pipeline.ingestion.mark_content_status.assert_not_called()
    if failure in {'json', 'result'}:
        pipeline.ingestion.mark_content_status.assert_not_called()
    if failure is None:
        pipeline.ingestion.mark_content_status.assert_called_once()
        assert pipeline.ingestion.mark_content_status.call_args.args[2] == 'completed'


@pytest.mark.parametrize('entry', ['run', 'resume_pending_analysis'])
@pytest.mark.parametrize('control', ['lease', 'admission', 'budget', 'storage', 'cancel'])
def test_real_pipeline_entry_preserves_control_error(tmp_path, monkeypatch, entry, control):
    from backend.audit_agent import pipeline
    from backend.audit_agent.job_store import JobStore
    from backend.investigation_creation.errors import LeaseLostError
    from backend.task_admission.store import AdmissionError
    errors = {'lease': LeaseLostError('lost'), 'admission': AdmissionError('stopped'),
              'budget': RecoveryWaitExhausted(), 'storage': AnalysisPersistenceError('storage failed'), 'cancel': InterruptedError('cancelled')}
    error = errors[control]
    jobs = JobStore(tmp_path / 'audit.sqlite3')
    jobs.create(job_id='task', platform='xhs', run_crawler=False)
    monkeypatch.setattr(pipeline.settings, 'app_auth_mode', 'disabled')
    instance = pipeline.AuditPipeline.__new__(pipeline.AuditPipeline)
    instance.job_id = 'task'
    instance._fenced_job_store = Mock(return_value=jobs)
    instance._assert_geographic_lease = Mock()
    original_get = jobs.get
    reads = []
    def read(*args, **kwargs):
        reads.append(True)
        if len(reads) == 1:
            raise error
        return original_get(*args, **kwargs)
    monkeypatch.setattr(jobs, 'get', read)
    with pytest.raises(type(error)) as caught:
        if entry == 'run':
            instance.run(SimpleNamespace(platform='xhs', crawl_mode='search', run_crawler=False))
        else:
            instance.resume_pending_analysis()
    assert caught.value is error
    assert original_get('task')['status'] != 'failed'


from test_triage_account_rotation import env


@pytest.mark.parametrize('delivery', ['ref', 'batch'])
@pytest.mark.parametrize('control', ['lease', 'admission', 'budget', 'storage', 'cancel'])
def test_real_stream_thread_returns_original_control_without_stop_or_replay(env, monkeypatch, delivery, control):
    import inspect
    import threading
    from backend.audit_agent import pipeline
    from backend.audit_agent.crawler_adapter import CrawlOutput
    from backend.investigation_creation.errors import LeaseLostError
    from backend.task_admission.store import AdmissionError
    from test_triage_account_rotation import _run_pipeline
    error = {'lease': LeaseLostError('lost stream claim'),
             'admission': AdmissionError('stream admission stopped'),
             'budget': RecoveryWaitExhausted(), 'storage': AnalysisPersistenceError('storage failed'), 'cancel': InterruptedError('cancelled')}[control]
    producer_done = threading.Event()
    calls, caller_names, threads, control_writes = [], [], [], []
    from backend.audit_agent.job_store import JobStore
    update_control = JobStore.update_control
    def tracked_control(self, job_id, **changes):
        control_writes.append(changes)
        return update_control(self, job_id, **changes)
    monkeypatch.setattr(JobStore, 'update_control', tracked_control)
    subject_failures = Mock()
    monkeypatch.setattr(pipeline.AuditPipeline, '_record_subject_failure', subject_failures)
    def analyze(self, subject):
        nonlocal error
        calls.append(subject.note_id)
        caller_names.append(inspect.currentframe().f_back.f_code.co_name)
        threads.append(threading.current_thread())
        assert producer_done.wait(5), 'producer must finish queueing before the control failure'
        if control == 'storage':
            from backend.audit_agent.comment_media_execution import save_text_receipt
            original_replace = __import__('os').replace
            def reject(source, target):
                if str(target).endswith('h1-storage-receipt.json'):
                    raise OSError(5, 'receipt write failed')
                return original_replace(source, target)
            with monkeypatch.context() as local:
                local.setattr('os.replace', reject)
                try:
                    save_text_receipt(pipeline.settings.outputs_dir / 'h1-storage-receipt.json',
                                      {'audit_status': 'completed'}, lambda: None, None)
                except AnalysisPersistenceError as exc:
                    error = exc
                    raise
        raise error
    monkeypatch.setattr(pipeline.AuditPipeline, '_analyze_subject', analyze)
    monkeypatch.setattr(pipeline.settings, 'stream_crawl_analysis', True)
    monkeypatch.setattr(pipeline.settings, 'batch_ingestion_enabled', delivery == 'ref')
    monkeypatch.setattr(pipeline.settings, 'batch_size', 1)
    monkeypatch.setattr(pipeline.settings, 'crawler_safety_enabled', False)
    original_run = pipeline.AuditPipeline.run
    def run(self, request):
        # Existing helper selects triage; this exercises both native stream forms.
        monkeypatch.setattr(pipeline.settings, 'triage_mode', 'off')
        return original_run(self, request)
    monkeypatch.setattr(pipeline.AuditPipeline, 'run', run)
    class Crawler:
        def run_search(self, *, content_callback, save_root, **kwargs):
            contents = [{'aweme_id': key, 'desc': 'offline text', 'aweme_type': '68'}
                        for key in ['first', 'second']]
            try:
                content_callback(contents, [])
            finally:
                producer_done.set()
            return CrawlOutput('dy', contents, [], save_root)
    with pytest.raises(type(error)) as caught:
        _run_pipeline(env, monkeypatch, Crawler(), env.add('stream-control'),
                      settings_auto_analyze=True, auto_analyze=True, analyze_limit=2,
                      max_total_notes=2, collect_media=False, collect_comments=False)
    assert caught.value is error
    assert calls == ['first']
    assert caller_names == ['analyze_stream_ref' if delivery == 'ref' else 'analyze_stream_batch']
    assert threads[0].name == 'audit-stream-analyzer-job-rot'
    assert not threads[0].is_alive()
    subject_failures.assert_not_called()
    job = pipeline.job_store.get('job-rot')
    assert not any(change.get('analysis_stop_requested') for change in control_writes)
    assert not job['control'].get('analysis_stop_requested')
    assert not job['control'].get('stop_all_requested')
    assert not any(log.get('error_code') == 'analysis_thread_failed' for log in job['logs'])
