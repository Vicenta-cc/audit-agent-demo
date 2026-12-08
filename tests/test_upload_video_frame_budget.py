"""Upload-only frame budgets and multi-sheet coverage, without provider calls."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.audit_agent import pipeline as module
from backend.audit_agent.models import AuditSubject
from backend.audit_agent.pipeline import AuditPipeline


@pytest.fixture
def video_pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(module.settings, "outputs_dir", tmp_path)
    monkeypatch.setattr(module.settings, "video_review_max_frames", 32)
    monkeypatch.setattr(module.settings, "video_ocr_max_frames", 16)
    monkeypatch.setattr(module.settings, "video_review_sheet_frames", 16)
    monkeypatch.setattr(module.settings, "video_review_asr_overlap_seconds", 4.0)
    monkeypatch.setattr(module.settings, "ocr_enabled", True)
    monkeypatch.setattr(module.settings, "ocr_concurrency", 1)
    monkeypatch.setattr(module.job_store, "log", Mock())
    p = AuditPipeline.__new__(AuditPipeline)
    p.job_id = "upload-frame-budget"
    p.rule_snapshot = {}
    p.available_frames = 64
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    p.audio = SimpleNamespace(
        extract_audio=Mock(return_value=audio),
        transcribe=Mock(return_value={
            "text": "test speech", "segments": [
                {"start": float(i), "end": float(i + 1), "text": f"speech {i}"}
                for i in range(100)
            ],
        }),
    )
    p._translate_transcript_if_needed = lambda transcript, *args: transcript

    def extract(video_path, output_dir, max_frames):
        return [
            {"frame_id": f"f{i + 1:04d}", "frame_number": i * 30,
             "timestamp": float(i), "path": str(output_dir / f"f{i + 1:04d}.png")}
            for i in range(min(p.available_frames, max_frames))
        ]

    p.frames = SimpleNamespace(
        extract_timeline_frames=Mock(side_effect=extract),
        video_meta=Mock(return_value=(30.0, 3000, 100.0)),
        create_contact_sheet=Mock(),
    )
    p.ocr = SimpleNamespace(scan_image=Mock(return_value={
        "text": "", "text_zh": "", "enabled": True,
    }))
    p.qwen = SimpleNamespace(enabled=True)
    p._active_library_policies = Mock(return_value=[{"id": "test", "title": "Test"}])
    p._render_review_sheet_prompt = Mock(return_value="test audit")
    p._audit_review_sheet = Mock(return_value={
        "segment_summary": "no risk", "segment_score": 0,
        "visual_risks": [], "ocr_risks": [], "asr_risks": [],
    })
    p._build_asr_context_chunks = Mock(wraps=p._build_asr_context_chunks)
    return p, video, tmp_path


@pytest.mark.parametrize("configured_sheet_frames", [8, 16])
@pytest.mark.parametrize("platform,visual_budget,ocr_budget", [
    ("local", 64, 32), ("dy", 32, 16), ("xhs", 32, 16), ("ks", 32, 16),
])
def test_budget_uses_subject_origin_not_downloaded_file_location(
    video_pipeline, monkeypatch, platform, visual_budget, ocr_budget, configured_sheet_frames,
):
    p, video, root = video_pipeline
    monkeypatch.setattr(module.settings, "video_review_sheet_frames", configured_sheet_frames)
    subject = AuditSubject(
        platform=platform, note_id="sample", url="", title="", desc="", author={},
        image_urls=[], video_urls=[], comments=[], local_video_paths=[str(video)],
    )
    result, = p._analyze_videos(subject, root / "videos")
    assert "errors" not in result
    assert p.frames.extract_timeline_frames.call_args.kwargs["max_frames"] == visual_budget
    assert len(result["timeline_frames"]) == visual_budget
    sheet_size = 16 if platform == "local" else configured_sheet_frames
    assert len(result["review_sheets"]) == visual_budget // sheet_size
    assert all(len(sheet["frame_ids"]) == sheet_size for sheet in result["review_sheets"])
    assert p.ocr.scan_image.call_count == ocr_budget
    assert result["ocr_metrics"]["max_frames"] == ocr_budget
    assert result["ocr_metrics"]["sampled_frames"] == ocr_budget
    assert result["ocr_metrics"]["ocr_calls"] == ocr_budget
    assert result["ocr_metrics"]["skipped_frames"] == visual_budget - ocr_budget
    expected_model = module.UPLOAD_VIDEO_REVIEW_MODEL if platform == "local" else module.settings.qwen_contact_sheet_model
    expected_side = 1440 if platform == "local" else module.settings.vl_image_max_side
    assert result["review_model"] == expected_model
    assert result["review_image_max_side"] == expected_side
    for call in p._audit_review_sheet.call_args_list:
        job = call.args[0]
        assert job["review_model"] == expected_model
        assert job["review_image_max_side"] == (1440 if platform == "local" else None)


@pytest.mark.parametrize("available_frames,expected_sizes,expected_ranges", [
    (7, [7], [(0.0, 100.0)]),
    (33, [16, 16, 1], [(0.0, 15.0), (15.0, 31.0), (31.0, 100.0)]),
    (48, [16, 16, 16], [(0.0, 15.0), (15.0, 31.0), (31.0, 100.0)]),
    (64, [16, 16, 16, 16], [(0.0, 15.0), (15.0, 31.0), (31.0, 47.0), (47.0, 100.0)]),
])
def test_all_upload_frames_reach_sheets_with_contiguous_ranges_and_asr_overlap(
    video_pipeline, available_frames, expected_sizes, expected_ranges,
):
    p, video, root = video_pipeline
    p.available_frames = available_frames
    result = p._analyze_video_file(
        0, video, root / "videos", "", "local", max_frames=64, ocr_max_frames=32,
    )
    assert "errors" not in result
    sheets = result["review_sheets"]
    assert [len(sheet["frame_ids"]) for sheet in sheets] == expected_sizes
    assert [(sheet["start"], sheet["end"]) for sheet in sheets] == expected_ranges
    expected_ids = [f"f{i + 1:04d}" for i in range(available_frames)]
    assert [frame_id for sheet in sheets for frame_id in sheet["frame_ids"]] == expected_ids
    assert [frame["frame_id"] for call in p.frames.create_contact_sheet.call_args_list
            for frame in call.args[0]] == expected_ids
    assert p._audit_review_sheet.call_count == len(expected_sizes)
    assert all(call.kwargs == {"columns": 4, "rows": 4}
               for call in p.frames.create_contact_sheet.call_args_list)
    asr_ranges = [(call.args[1], call.args[2])
                  for call in p._build_asr_context_chunks.call_args_list]
    assert asr_ranges == [
        (max(0.0, start - (4.0 if i else 0.0)),
         min(100.0, end + (4.0 if i < len(sheets) - 1 else 0.0)))
        for i, (start, end) in enumerate(expected_ranges)
    ]
    assert p.ocr.scan_image.call_count == min(available_frames, 32)
    assert result["ocr_metrics"]["max_frames"] == 32
    assert result["ocr_metrics"]["candidate_frames"] == available_frames
    assert result["ocr_metrics"]["sampled_frames"] == min(available_frames, 32)
    assert result["ocr_metrics"]["errors"] == 0
    sampled_times = [call.kwargs["timestamp"] for call in p.ocr.scan_image.call_args_list]
    assert sampled_times[0] == 0.0
    assert sampled_times[-1] == float(available_frames - 1)
