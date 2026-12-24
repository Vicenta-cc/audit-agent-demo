"""Real internal writers, stream propagation and Worker reconciliation boundaries."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from backend.investigation_creation.errors import InvestigationCreationError
from backend.audit_agent.collection_wait import RecoveryWaitExhausted
from backend.audit_agent.analysis_errors import AnalysisPersistenceError


from test_analysis_persistence_boundary import subject_block


def test_internal_receipt_io_error_interrupts_without_post_failure(subject_block, tmp_path, monkeypatch):
    from backend.audit_agent import comment_media_execution as cm
    error = OSError(5, 'isolated injected receipt I/O error')
    def replace(*args):
        raise error
    monkeypatch.setattr(cm.os, 'replace', replace)
    def analysis(subject):
        cm.save_text_receipt(tmp_path / 'receipt.json', {'audit_status': 'completed'}, lambda: None, None)
    pipeline = SimpleNamespace(job_id='task', ingestion=SimpleNamespace(
        claim_content_for_analysis=Mock(return_value=True), mark_content_status=Mock()),
        _begin_subject_audit=Mock(), _analyze_subject=Mock(side_effect=analysis),
        _assert_authoritative_provider_healthy=Mock(), _write_result_json=Mock(),
        _persist_audit_result=Mock(), _record_subject_failure=Mock())
    env = dict(AnalysisPersistenceError=AnalysisPersistenceError, InvestigationCreationError=InvestigationCreationError, RecoveryWaitExhausted=RecoveryWaitExhausted,
        self=pipeline, subject=SimpleNamespace(note_id='one'), subject_key='one', ref={}, subject_ref={},
        request=SimpleNamespace(platform='dy'), output=SimpleNamespace(platform='dy'), platform='dy',
        analyze_limit=1, wait_if_analysis_paused=lambda: True, analysis_can_continue=lambda: True,
        _analysis_lock_for=lambda _: nullcontext(), results=[], analyzed_ids=set(),
        job_store=SimpleNamespace(update=Mock(),log=Mock()), CollectionRouteError=type('RouteError',(Exception,),{}),
        defer_stream_subject=Mock())
    # The real writer must mark the error; a generic provider OSError remains local.
    with pytest.raises(Exception) as caught:
        exec(subject_block,env)
    assert type(caught.value).__name__ == 'AnalysisPersistenceError'
    assert caught.value.__cause__ is error
    pipeline._record_subject_failure.assert_not_called()
    pipeline._write_result_json.assert_not_called()
    pipeline.ingestion.mark_content_status.assert_not_called()


def test_publish_cleanup_preserves_control_object(tmp_path, monkeypatch):
    from backend.investigation_creation.execution_health import publish_json
    from backend.investigation_creation.errors import LeaseLostError
    error = LeaseLostError('claim lost')
    def denied(*args, **kwargs):
        raise error
    monkeypatch.setattr(Path, 'replace', denied)
    monkeypatch.setattr(Path, 'unlink', Mock(side_effect=OSError(5, 'cleanup failed')))
    with pytest.raises(LeaseLostError) as caught:
        publish_json(tmp_path / 'receipt.json', {})
    assert caught.value is error
    assert not (tmp_path / 'receipt.json').exists()
    assert len(list(tmp_path.iterdir())) == 1  # unpublished temporary cannot be removed


@pytest.mark.parametrize('failure', ['mkdir', 'replace'])
@pytest.mark.parametrize('writer', ['evidence', 'asr', 'gap', 'mapping'])
def test_required_json_writers_mark_file_errors(tmp_path, monkeypatch, failure, writer):
    from backend.audit_agent import pipeline as module
    from backend.audit_agent.models import AuditSubject
    from backend.audit_agent.qwen_client import QwenContentBlockedError
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id = 'private'
    p._geographic_commit_guard = nullcontext
    p._is_ruleset_v2 = lambda: False
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path)
    error = OSError(5, 'required evidence unavailable')
    monkeypatch.setattr(Path, failure, Mock(side_effect=error))
    subject = AuditSubject('dy', 'post', '', '', '', {}, [], [], [])
    with pytest.raises(AnalysisPersistenceError) as caught:
        if writer == 'evidence':
            p._write_evidence_index('post', {})
        elif writer == 'asr':
            p._persist_asr_raw({'raw': {'text': 'done'}}, tmp_path / 'asr.json', tmp_path)
        elif writer == 'gap':
            p._record_audit_gap(QwenContentBlockedError(), stage='fusion_audit', label='post')
        else:
            p._write_comment_id_failure(subject, [], {}, 1, 'one')
    assert caught.value.__cause__ is error


def test_receipt_cleanup_preserves_control_object(tmp_path, monkeypatch):
    from backend.audit_agent.comment_media_execution import save_text_receipt
    from backend.investigation_creation.errors import LeaseLostError
    error = LeaseLostError('claim lost')
    def stop():
        raise error
    monkeypatch.setattr(Path, 'unlink', Mock(side_effect=OSError(5, 'cleanup failed')))
    with pytest.raises(LeaseLostError) as caught:
        save_text_receipt(tmp_path / 'receipt.json', {}, stop, None)
    assert caught.value is error
    assert not (tmp_path / 'receipt.json').exists()
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize('writer', ['receipt', 'publish'])
def test_cleanup_error_without_primary_remains_visible(tmp_path, monkeypatch, writer):
    from backend.audit_agent.comment_media_execution import save_text_receipt
    from backend.investigation_creation.execution_health import publish_json
    error = OSError(5, 'cleanup failed after publication')
    monkeypatch.setattr(Path, 'unlink', Mock(side_effect=error))
    with pytest.raises((AnalysisPersistenceError, OSError)) as caught:
        if writer == 'receipt':
            save_text_receipt(tmp_path / 'receipt.json', {}, lambda: None, None)
        else:
            publish_json(tmp_path / 'receipt.json', {})
    assert (caught.value.__cause__ or caught.value) is error
    assert (tmp_path / 'receipt.json').exists()


from test_investigation_creation_conversation import creation_stack


def test_worker_interrupts_real_pipeline_on_internal_receipt_failure(creation_stack, tmp_path, monkeypatch):
    from test_upload_worker_contract import prepared
    from backend.audit_agent.pipeline import AuditPipeline
    from backend.audit_agent.comment_media_execution import save_text_receipt
    calls = []
    def analyze(self, subject):
        calls.append(subject.note_id)
        save_text_receipt(tmp_path / 'worker-receipt.json', {'audit_status': 'completed'}, lambda: None, None)
    original_replace = __import__('os').replace
    def fail_receipt(source, target):
        if str(target).endswith('worker-receipt.json'):
            raise OSError(5, 'provider success receipt failed')
        return original_replace(source, target)
    monkeypatch.setattr(AuditPipeline, '_analyze_subject', analyze)
    monkeypatch.setattr('os.replace', fail_receipt)
    app, run, adapter, worker = prepared(creation_stack, count=2)
    from backend.audit_agent import pipeline as module
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    result = worker._execute_claimed_run(run)
    assert result.status.value == 'INTERRUPTED'
    assert result.error_code == 'pipeline_result_unknown'
    assert len(calls) == 1, result.error_message
    assert 'cause=filesystem' in result.error_message and 'errno=5' in result.error_message
    assert 'provider success receipt failed' not in result.error_message
    assert app_store_message(creation_stack, run.id) == result.error_message
    state = adapter.get_job_state(result.job_id)
    assert state['task_stats']['failed_analysis_count'] == 0
    assert not state['audit_results']
    assert not result.report_version_id


from test_fusion_comment_boundary import pipeline


@pytest.mark.parametrize('failure', ['batch', 'text', 'budget', 'media'])
def test_real_comment_entry_does_not_repeat_successful_provider(pipeline, tmp_path, monkeypatch, failure):
    from hashlib import sha256
    import json
    from PIL import Image
    from backend.audit_agent import comment_media_execution as execution
    from backend.audit_agent import pipeline as module
    from backend.audit_agent.models import AuditSubject
    source = tmp_path / 'source.png'
    Image.new('RGB', (20, 20), 'red').save(source)
    subject = AuditSubject('dy', 'post', '', 'title', 'desc', {}, [], [],
                           [{'comment_id': 'c', 'content': 'body'}])
    subject.comment_media_manifest = dict(identity={'post': 'post'}, resources=[dict(
        comment_id='c', source_text='body', resource_id='r', status='completed',
        local_path=str(source), sha256=sha256(source.read_bytes()).hexdigest())])
    pipeline.prompt_profile_snapshot['comment_media_config'] = dict(
        max_seconds=90, max_requests=2, rule_ids=['rule.a'], decode_budget=dict(
            max_bytes=10000, max_pixels=10000, max_total_pixels=50000,
            max_frames=100, max_seconds=5, max_output_bytes=10000))
    pipeline.translator = SimpleNamespace(should_translate=lambda *_: False)
    pipeline._assert_authoritative_provider_healthy = lambda: None
    pipeline._begin_subject_audit = lambda: None
    pipeline._pack_v2_comment_audit_batches = lambda subject, summary, comments, **kw: ([comments], {})
    text_provider = Mock(return_value={'c': dict(audit_status='completed', risk_level='none')})
    pipeline._audit_comment_batch_with_fallback = text_provider
    media_calls = []
    def media(prepared, **kwargs):
        kwargs['before_request'](1)
        media_calls.append(prepared['path'])
        return dict(resource_id='r', audit_status='completed', attempts_used=1,
                    contract_version='comment-media-v1', findings=[])
    monkeypatch.setattr(execution, 'audit_comment_media', media)
    monkeypatch.setattr(module.job_store, 'log', lambda *a, **kw: None)
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path)
    original_replace = __import__('os').replace
    error = OSError(5, 'isolated required evidence write')
    def replace(src, target):
        path = Path(target)
        payload = json.loads(Path(src).read_text()) if path.suffix == '.json' else {}
        failed = (failure == 'text' and path.name.startswith('text-')
                  or failure == 'budget' and 'attempts_used' in payload and 'result' not in payload
                  or failure == 'media' and 'attempts_used' in payload and 'result' in payload)
        if failed:
            raise error
        return original_replace(src, target)
    monkeypatch.setattr('os.replace', replace)
    original_open = Path.open
    def open_receipt(path, mode='r', *args, **kwargs):
        if failure == 'batch' and mode == 'x' and path.parent.name == 'comment_audit_batches':
            raise error
        return original_open(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', open_receipt)
    with pytest.raises(AnalysisPersistenceError) as caught:
        pipeline._audit_comments(subject, 'summary')
    assert caught.value.__cause__ is error
    text_provider.assert_called_once()
    assert len(media_calls) == (1 if failure == 'media' else 0)
    if failure == 'media':
        receipts = [json.loads(p.read_text()) for p in (tmp_path / pipeline.job_id / 'comment_media_receipts').glob('*.json')]
        assert any(p.get('attempts_used') == 1 and 'result' not in p for p in receipts)


@pytest.mark.parametrize('fmt', ['PNG', 'GIF', 'HEIC'])
@pytest.mark.parametrize('failure', ['mkdir', 'save', 'replace'])
def test_comment_visual_output_errors_are_storage_failures(tmp_path, monkeypatch, fmt, failure):
    from PIL import Image
    from test_comment_media_decode import prepare
    from test_comment_media_heic import write_heic
    source = tmp_path / ('source.' + fmt.lower())
    if fmt == 'HEIC':
        write_heic(source, primary=1)
    else:
        frames = [Image.new('RGB', (20, 20), color) for color in ('red', 'blue')]
        kwargs = dict(save_all=True, append_images=frames[1:], duration=100) if fmt == 'GIF' else {}
        frames[0].save(source, **kwargs)
    error = OSError(13, 'output permission denied')
    if failure == 'mkdir':
        monkeypatch.setattr(Path, 'mkdir', Mock(side_effect=error))
    elif failure == 'save':
        monkeypatch.setattr(Image.Image, 'save', Mock(side_effect=error))
    else:
        monkeypatch.setattr('os.replace', Mock(side_effect=error))
    with pytest.raises(AnalysisPersistenceError) as caught:
        prepare(source, tmp_path)
    assert caught.value.__cause__ is error


@pytest.mark.parametrize('failed_write', [1, 2])
def test_evidence_index_failure_does_not_repeat_fusion(tmp_path, monkeypatch, failed_write):
    from backend.audit_agent import pipeline as module
    from backend.audit_agent.models import AuditSubject
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id = 'private'
    p._geographic_commit_guard = nullcontext
    for name in ('_translate_subject_texts', '_validate_authoritative_subject_configuration'):
        setattr(p, name, Mock())
    for name in ('_analyze_images', '_analyze_videos', '_audit_comments', '_normalize_evidence_items', '_comment_evidence_items'):
        setattr(p, name, Mock(return_value=[]))
    p._media_summary_for_comment_audit = Mock(return_value='')
    p._build_evidence_index = Mock(return_value={})
    p._render_compact_fusion_prompt = Mock(return_value='prompt')
    p._is_ruleset_v2 = lambda: False
    p._run_fusion_audit = Mock(return_value={})
    p._recover_truncated_fusion_audit = lambda value: value
    p._ensure_content_title = Mock(return_value='title')
    monkeypatch.setattr(module.job_store, 'log', Mock())
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path)
    replace = Path.replace
    writes = []
    error = OSError(5, 'index publication failed')
    def fail_index(self, target):
        writes.append(target)
        if len(writes) == failed_write:
            raise error
        return replace(self, target)
    monkeypatch.setattr(Path, 'replace', fail_index)
    with pytest.raises(AnalysisPersistenceError) as caught:
        p._analyze_subject_with_capacity(AuditSubject('dy', 'post', '', '', '', {}, [], [], []))
    assert caught.value.__cause__ is error
    assert p._run_fusion_audit.call_count == failed_write - 1


from test_partial_media_content_blocks import pipeline as video_pipeline


def test_asr_receipt_failure_survives_video_catches(video_pipeline, tmp_path, monkeypatch):
    from test_partial_media_content_blocks import setup_provider
    from test_asr_partial_audit import configure_audio, video_subject
    setup_provider(video_pipeline, bad_sheets=())
    transcribe = Mock(return_value={'text': '', 'segments': [], 'provider': 'xfyun', 'raw': {'done': True}})
    configure_audio(video_pipeline, tmp_path, transcribe)
    original = Path.replace
    error = OSError(5, 'ASR evidence failed')
    def replace(self, target):
        if Path(target).name == 'asr_raw.json':
            raise error
        return original(self, target)
    monkeypatch.setattr(Path, 'replace', replace)
    with pytest.raises(AnalysisPersistenceError) as caught:
        video_pipeline._analyze_subject_with_capacity(video_subject(tmp_path))
    assert caught.value.__cause__ is error
    transcribe.assert_called_once()
    video_pipeline.qwen.analyze_image.assert_not_called()
    video_pipeline.qwen.audit_text.assert_not_called()


def test_visual_cleanup_does_not_mask_cancellation(tmp_path, monkeypatch):
    from PIL import Image
    from backend.audit_agent import comment_media as module
    from test_comment_media_decode import prepare
    source = tmp_path / 'source.png'
    Image.new('RGB', (20, 20)).save(source)
    error = InterruptedError('cancel before publication')
    monkeypatch.setattr(module, '_publish_visual', Mock(side_effect=error))
    monkeypatch.setattr(module.TemporaryDirectory, 'cleanup', Mock(side_effect=OSError(5, 'cleanup failed')))
    with pytest.raises(InterruptedError) as caught:
        prepare(source, tmp_path)
    assert caught.value is error


@pytest.mark.parametrize('kind', ['batch', 'fusion'])
def test_exclusive_evidence_collision_preserves_existing_bytes(pipeline, tmp_path, monkeypatch, kind):
    from backend.audit_agent import pipeline as module
    from backend.audit_agent.models import AuditSubject
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path)
    monkeypatch.setattr(module, 'time_ns', lambda: 123)
    monkeypatch.setattr(module.job_store, 'log', Mock())
    pipeline._is_ruleset_v2 = lambda: False
    pipeline._geographic_commit_guard = nullcontext
    if kind == 'batch':
        target = tmp_path / pipeline.job_id / 'comment_audit_batches' / 'post-1-123.json'
        pipeline.translator = SimpleNamespace(should_translate=lambda *_: False)
        pipeline._assert_authoritative_provider_healthy = lambda: None
        pipeline._begin_subject_audit = lambda: None
        provider = Mock(return_value={'c': dict(audit_status='completed', risk_level='none')})
        pipeline._audit_comment_batch_with_fallback = provider
        subject = AuditSubject('dy', 'post', '', '', '', {}, [], [], [{'comment_id': 'c', 'content': 'body'}])
        invoke = lambda: pipeline._audit_comments(subject, '')
    else:
        target = tmp_path / pipeline.job_id / 'assets' / 'post' / 'fusion_failures' / 'attempt-1-123.json'
        provider = Mock(return_value={})
        pipeline.qwen = SimpleNamespace(audit_text=provider, last_raw_response=lambda: {})
        pipeline._fusion_visible_ids = lambda _: set()
        def invalid(_):
            raise module.FusionAuditContractError('invalid evidence')
        invoke = lambda: pipeline._run_fusion_audit('post', 'prompt', contract_validator=invalid)
    target.parent.mkdir(parents=True)
    original = b'{"prior_evidence":"immutable"}\n'
    target.write_bytes(original)
    with pytest.raises(AnalysisPersistenceError) as caught:
        invoke()
    assert isinstance(caught.value.__cause__, FileExistsError)
    assert target.read_bytes() == original
    provider.assert_called_once()


from test_analysis_claim_retry import claim, run_writer, store


@pytest.mark.parametrize('writer', ['receipt', 'execution_json'])
def test_internal_receipt_fence_busy_never_marks_subject_failed(subject_block, claim, tmp_path, writer):
    from backend.audit_agent.comment_media_execution import save_text_receipt
    from backend.audit_agent.pipeline import AuditPipeline
    from backend.investigation_creation.execution_health import RunFenceBusy
    path = tmp_path / 'fenced-receipt.json'
    publication = SimpleNamespace(_execution_health=claim.health)
    def analyze(subject):
        # Release the real writer before the per-subject catch runs. This makes
        # a mistaken failed/skip_post write possible, rather than hiding it
        # behind a continuing lock or lost execution claim.
        with run_writer(claim):
            if writer == 'receipt':
                save_text_receipt(path, {'audit_status': 'completed'}, lambda: None, claim.health)
            else:
                AuditPipeline._write_execution_json(publication, path, {'audit_status': 'completed'})
    pipeline = SimpleNamespace(job_id='task', ingestion=SimpleNamespace(
        claim_content_for_analysis=Mock(return_value=True), mark_content_status=Mock()),
        _begin_subject_audit=Mock(), _analyze_subject=Mock(side_effect=analyze),
        _assert_authoritative_provider_healthy=Mock(), _write_result_json=Mock(),
        _persist_audit_result=Mock(), _record_subject_failure=Mock())
    env = dict(AnalysisPersistenceError=AnalysisPersistenceError, InvestigationCreationError=InvestigationCreationError,
        RecoveryWaitExhausted=RecoveryWaitExhausted, self=pipeline,
        subject=SimpleNamespace(note_id='one'), subject_key='one', ref={}, subject_ref={},
        request=SimpleNamespace(platform='dy'), output=SimpleNamespace(platform='dy'), platform='dy',
        analyze_limit=1, wait_if_analysis_paused=lambda: True, analysis_can_continue=lambda: True,
        _analysis_lock_for=lambda _: nullcontext(), results=[], analyzed_ids=set(),
        job_store=SimpleNamespace(update=Mock(), log=Mock()),
        CollectionRouteError=type('RouteError', (Exception,), {}), defer_stream_subject=Mock())
    with pytest.raises(AnalysisPersistenceError) as caught:
        exec(subject_block, env)
    assert isinstance(caught.value.__cause__, RunFenceBusy)
    assert caught.value.__cause__.run_connection_closed
    claim.health.checkpoint()  # The original claim remains healthy after release.
    pipeline._analyze_subject.assert_called_once()
    pipeline._record_subject_failure.assert_not_called()
    pipeline._write_result_json.assert_not_called()
    pipeline.ingestion.mark_content_status.assert_not_called()
    assert not path.exists()


@pytest.mark.parametrize('writer', ['receipt', 'execution_json'])
def test_worker_interrupts_on_real_receipt_run_writer_contention(creation_stack, tmp_path, monkeypatch, writer):
    import sqlite3
    from backend.audit_agent.pipeline import AuditPipeline
    from backend.audit_agent.comment_media_execution import save_text_receipt
    from backend.investigation_creation.execution_health import RunFenceBusy
    from test_upload_worker_contract import prepared
    calls, failures = [], []
    path = tmp_path / 'worker-fenced-receipt.json'
    def analyze(self, subject):
        calls.append(subject.note_id)
        db = sqlite3.connect(self._execution_health.store.db_path, timeout=0)
        db.execute('BEGIN IMMEDIATE')
        try:
            if writer == 'receipt':
                save_text_receipt(path, {'audit_status': 'completed'}, lambda: None, self._execution_health)
            else:
                self._write_execution_json(path, {'audit_status': 'completed'})
        except Exception as error:
            failures.append(error)
            raise
        finally:
            db.rollback()
            db.close()
    monkeypatch.setattr(AuditPipeline, '_analyze_subject', analyze)
    app, run, adapter, worker = prepared(creation_stack, count=2)
    from backend.audit_agent import pipeline as module
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    result = worker._execute_claimed_run(run)
    assert result.status.value == 'INTERRUPTED'
    assert result.error_code == 'pipeline_result_unknown'
    assert len(calls) == len(failures) == 1
    assert isinstance(failures[0], AnalysisPersistenceError)
    assert isinstance(failures[0].__cause__, RunFenceBusy)
    assert failures[0].__cause__.run_connection_closed
    assert 'cause=run_fence_busy' in result.error_message and 'sqlite_errorcode=5' in result.error_message
    assert app_store_message(creation_stack, run.id) == result.error_message
    state = adapter.get_job_state(result.job_id)
    assert state['task_stats']['failed_analysis_count'] == 0
    assert not state['audit_results']
    assert not result.report_version_id
    assert not path.exists()


@pytest.mark.parametrize('writer', ['receipt', 'execution_json'])
@pytest.mark.parametrize('control', ['lease', 'cancel'])
def test_receipt_run_fence_preserves_control_identity(claim, tmp_path, monkeypatch, writer, control):
    from backend.audit_agent.comment_media_execution import save_text_receipt
    from backend.audit_agent.pipeline import AuditPipeline
    from backend.investigation_creation.errors import LeaseLostError
    error = LeaseLostError('claim lost before publication') if control == 'lease' else InterruptedError('cancelled')
    monkeypatch.setattr(claim.health, 'check', Mock(side_effect=error))
    path = tmp_path / 'cancelled-publication.json'
    with pytest.raises(type(error)) as caught:
        if writer == 'receipt':
            save_text_receipt(path, {'audit_status': 'completed'}, lambda: None, claim.health)
        else:
            AuditPipeline._write_execution_json(SimpleNamespace(_execution_health=claim.health), path, {})
    assert caught.value is error
    assert not path.exists()


@pytest.mark.parametrize('writer', ['receipt', 'execution_json'])
def test_native_fence_cantopen_is_not_a_post_failure(creation_stack, tmp_path, monkeypatch, writer):
    import inspect
    import json
    import sqlite3
    from test_upload_worker_contract import prepared
    from backend.audit_agent.pipeline import AuditPipeline
    from backend.audit_agent.comment_media_execution import save_text_receipt
    from backend.audit_agent import pipeline as module
    real_connect = sqlite3.connect
    calls, errors = [], []
    def analyze(self, subject):
        calls.append(subject.note_id)
        def connect(database, *args, **kwargs):
            caller = inspect.currentframe().f_back
            if caller.f_code.co_name == 'commit_guard' and caller.f_code.co_filename.endswith('/execution_health.py'):
                # Actual SQLite CANTOPEN; scoped to this publication fence only.
                # Other Stores and subsequent failure recording remain healthy.
                return real_connect(str(tmp_path / 'nonexistent-parent' / 'fence.sqlite3'), *args, **kwargs)
            return real_connect(database, *args, **kwargs)
        with monkeypatch.context() as local:
            local.setattr(sqlite3, 'connect', connect)
            try:
                path = tmp_path / f'{subject.note_id}.json'
                if writer == 'receipt':
                    save_text_receipt(path, {'audit_status': 'completed'}, lambda: None, self._execution_health)
                else:
                    self._write_execution_json(path, {'audit_status': 'completed'})
            except Exception as error:
                errors.append({'type': type(error).__name__, 'sqlite_errorcode': getattr(error, 'sqlite_errorcode', None),
                               'cause_type': type(error.__cause__).__name__ if error.__cause__ else None,
                               'cause_sqlite_errorcode': getattr(error.__cause__, 'sqlite_errorcode', None)})
                raise
    monkeypatch.setattr(AuditPipeline, '_analyze_subject', analyze)
    _, run, adapter, worker = prepared(creation_stack, count=2)
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    result = worker._execute_claimed_run(run)
    state = adapter.get_job_state(result.job_id)
    evidence = {'writer': writer, 'run_status': result.status.value, 'run_error_code': result.error_code,
                'calls': len(calls), 'errors': errors, 'failed_analysis_count': state['task_stats']['failed_analysis_count'],
                'report_version': result.report_version_id, 'results_count': len(state['audit_results'])}
    (tmp_path / 'native-fence-result.json').write_text(json.dumps(evidence, indent=2))
    assert result.status.value == 'INTERRUPTED', evidence
    assert result.error_code == 'pipeline_result_unknown'
    assert len(calls) == 1 and state['task_stats']['failed_analysis_count'] == 0

    assert not result.report_version_id and not state['audit_results']
    assert errors == [{'type': 'AnalysisPersistenceError', 'sqlite_errorcode': None,
                       'cause_type': 'OperationalError', 'cause_sqlite_errorcode': 14}]
    assert 'cause=sqlite' in result.error_message
    assert 'sqlite_errorcode=14' in result.error_message
    assert str(tmp_path) not in result.error_message
    assert app_store_message(creation_stack, run.id) == result.error_message


def app_store_message(stack, run_id):
    # Read the durable Run, not just the exception object in the Worker stack.
    return stack['app_service'].store.get_run_for_worker(run_id).error_message
