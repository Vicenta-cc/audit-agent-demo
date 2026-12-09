"""Required timeline outputs fail as storage, after real frame extraction.

Only the ASR/model boundary is substituted; SQLite, Worker and frame extraction
are real and private. Faults target one output operation, not the whole disk.
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.audit_agent.analysis_errors import AnalysisPersistenceError
from backend.audit_agent.video_processor import DemoFrameExtractor
from test_frame_extractor_runtime import transition_video
from test_investigation_creation_conversation import creation_stack
from test_upload_video_frame_budget import video_pipeline


@pytest.fixture(params=['mkdir', 'copy', 'index'])
def failed_timeline_write(request, monkeypatch):
    from backend.audit_agent import video_processor as module
    error = OSError(5, 'private https://fixture.invalid/?token=secret /private/path')
    calls = []
    def fail():
        calls.append(True)
        raise error
    if request.param == 'mkdir':
        original = Path.mkdir
        def mkdir(path, *args, **kwargs):
            if path.name == 'frames_00':
                fail()
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'mkdir', mkdir)
    elif request.param == 'copy':
        original = module.shutil.copy2
        def copy(source, target, *args, **kwargs):
            if Path(target).parent.name == 'frames_00' and Path(target).name.startswith('f'):
                fail()
            return original(source, target, *args, **kwargs)
        monkeypatch.setattr(module.shutil, 'copy2', copy)
    else:
        original = Path.write_text
        def write(path, *args, **kwargs):
            if path.name == 'timeline_index.json':
                fail()
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'write_text', write)
    return error, calls


def test_actual_video_outputs_preserve_storage_cause(video_pipeline, transition_video, failed_timeline_write):
    pipeline, _, root = video_pipeline
    pipeline.authoritative_m3 = True
    pipeline._validate_authoritative_asr_configuration = lambda: None
    pipeline._validated_authoritative_transcript = lambda transcript: transcript
    pipeline.frames = DemoFrameExtractor()
    error, writes = failed_timeline_write
    with pytest.raises(AnalysisPersistenceError) as caught:
        pipeline._analyze_video_file(0, transition_video, root / 'videos', '', 'local',
                                     max_frames=12, ocr_max_frames=4)
    assert caught.value.__cause__ is error
    assert writes == [True]
    pipeline.audio.transcribe.assert_called_once()
    pipeline._audit_review_sheet.assert_not_called()
    pipeline.ocr.scan_image.assert_not_called()
    assert 'errno=5' in str(caught.value)
    assert 'secret' not in str(caught.value) and '/private/path' not in str(caught.value)


def test_worker_interrupts_after_asr_on_required_video_write_failure(
    creation_stack, transition_video, failed_timeline_write, tmp_path, monkeypatch,
):
    from backend.audit_agent import pipeline as module
    from backend.audit_agent.models import AuditSubject
    from test_upload_worker_contract import prepared
    original_analyze = module.AuditPipeline._analyze_videos
    calls, errors = [], []
    transcribe = Mock(return_value={'text': 'test speech', 'segments': [], 'provider': 'xfyun',
                                   'raw': {'text': 'test speech', 'segments': []}})
    visual = Mock()
    audio_file = tmp_path / 'stub-provider-input.wav'
    audio_file.write_bytes(b'isolated ASR transport substitute')
    def analyze(self, subject):
        calls.append(subject.note_id)
        self.audio = SimpleNamespace(extract_audio=Mock(return_value=audio_file), transcribe=transcribe)
        self.frames = DemoFrameExtractor()
        self._validate_authoritative_asr_configuration = lambda: None
        self._translate_transcript_if_needed = lambda transcript, *args: transcript
        self._audit_review_sheet = visual
        # Retain the real Worker/pipeline per-subject boundary and formal video
        # chain; omit unrelated image/text/fusion preparation for this probe.
        video_subject = AuditSubject('local', subject.note_id, '', '', '', {}, [], [], [],
                                     local_video_paths=[str(transition_video)])
        try:
            original_analyze(self, video_subject, module.settings.outputs_dir / self.job_id / 'videos')
        except Exception as error:
            errors.append(error)
            raise
    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject', analyze)
    app, run, adapter, worker = prepared(creation_stack, count=2)
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    result = worker._execute_claimed_run(run)
    state = adapter.get_job_state(result.job_id)
    assert result.status.value == 'INTERRUPTED', result.error_message
    assert result.error_code == 'pipeline_result_unknown'
    assert len(calls) == len(errors) == 1
    error, writes = failed_timeline_write
    assert writes == [True]
    assert isinstance(errors[0], AnalysisPersistenceError) and errors[0].__cause__ is error
    transcribe.assert_called_once()
    visual.assert_not_called()
    assert state['task_stats']['failed_analysis_count'] == 0
    assert not state['audit_results'] and not result.report_version_id
    stored = app.store.get_run_for_worker(run.id)
    assert stored.error_message == result.error_message
    assert 'cause=filesystem' in stored.error_message and 'errno=5' in stored.error_message
    assert 'secret' not in stored.error_message and '/private/path' not in stored.error_message
    receipts = list((module.settings.outputs_dir / result.job_id).rglob('asr_raw.json'))
    assert len(receipts) == 1 and json.loads(receipts[0].read_text())['dolphin_raw']['text'] == 'test speech'
