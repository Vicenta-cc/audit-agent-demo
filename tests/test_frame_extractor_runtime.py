"""The installed ffmpeg and real cv2 must agree with the extraction contract."""
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from backend.audit_agent import video_processor as video


@pytest.fixture
def transition_video(tmp_path, monkeypatch):
    ffmpeg = os.environ.get('FFMPEG_PATH')
    assert ffmpeg and Path(ffmpeg).is_file(), 'explicit test ffmpeg is required'
    path = tmp_path / 'transitions.mp4'
    command = [ffmpeg, '-hide_banner', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'testsrc2=size=96x64:rate=10:duration=1',
        '-f', 'lavfi', '-i', 'color=c=blue:size=96x64:rate=10:duration=1',
        '-f', 'lavfi', '-i', 'testsrc2=size=96x64:rate=10:duration=1',
        '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
        '-map', '[v]', '-c:v', 'mpeg4', '-q:v', '2', '-y', str(path)]
    built = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert built.returncode == 0, built.stderr
    monkeypatch.setattr(video.settings, 'ffmpeg_path', ffmpeg)
    monkeypatch.setattr(video.settings, 'video_scene_threshold', .2)
    monkeypatch.setattr(video.settings, 'video_fps_floor_seconds', 10)
    return path


def test_installed_ffmpeg_extracts_real_transitions_and_publishes_timeline(transition_video, tmp_path):
    extractor = video.DemoFrameExtractor()
    candidates = extractor._extract_ffmpeg_candidates(transition_video, tmp_path / 'probe', 10, .2, 10)
    timestamps = [item['timestamp'] for item in candidates]
    assert any(abs(t - 1) < .11 for t in timestamps), timestamps
    assert any(abs(t - 2) < .11 for t in timestamps), timestamps
    frames = extractor.extract_timeline_frames(transition_video, tmp_path / 'frames', 12)
    timeline = json.loads((tmp_path / 'frames/timeline_index.json').read_text())
    assert timeline['extraction']['extractor'] == 'ffmpeg_scene_or_floor'
    assert timeline['extraction']['ffmpeg_returncode'] == 0
    assert timeline['extraction']['fallback_reason'] is None
    assert frames and all(Path(frame['path']).is_file() for frame in frames)
    sheet = tmp_path / 'contact.jpg'
    extractor.create_contact_sheet(frames, sheet)
    assert sheet.is_file() and sheet.stat().st_size > 0


def test_ffmpeg_failure_keeps_real_cv2_fallback_and_bounded_diagnostic(transition_video, tmp_path, monkeypatch):
    real_run = subprocess.run
    def run(command, **kwargs):
        if '-vf' in command:
            return SimpleNamespace(returncode=8, stdout='', stderr=(
                "Unrecognized option 'vsync'.\nError splitting the argument list: Option not found\n"
                'private input https://fixture.invalid/?token=private-secret\n' * 100))
        return real_run(command, **kwargs)
    monkeypatch.setattr(video.subprocess, 'run', run)
    frames = video.DemoFrameExtractor().extract_timeline_frames(transition_video, tmp_path / 'fallback', 12)
    timeline = json.loads((tmp_path / 'fallback/timeline_index.json').read_text())
    diagnostic = timeline['extraction']
    assert diagnostic['extractor'] == 'opencv_scene_or_floor'
    assert diagnostic['ffmpeg_returncode'] == 8
    assert diagnostic['fallback_reason'] == 'ffmpeg_nonzero_exit'
    assert diagnostic['stderr_summary'] == 'unsupported_option'
    assert 'private-secret' not in json.dumps(diagnostic)
    assert frames and all(Path(frame['path']).is_file() for frame in frames)

