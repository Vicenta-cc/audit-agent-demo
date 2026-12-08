"""Video response contract correction and private failure evidence regressions."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.audit_agent import pipeline as module
from backend.audit_agent.pipeline import AuditPipeline, AuditProviderCallError
from backend.audit_agent.qwen_client import (
    ChatCompletionText, QwenClient, QwenContentBlockedError, QwenProviderError,
)
from backend.investigation_creation.errors import LeaseLostError


def valid():
    return {"segment_summary": "正常内容", "segment_score": 0,
            "visual_risks": [], "ocr_risks": [], "asr_risks": []}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(module.settings, "outputs_dir", tmp_path)
    monkeypatch.setattr(module.job_store, "log", Mock())
    p = AuditPipeline.__new__(AuditPipeline)
    p.job_id = "video-diagnostics"
    p.rule_snapshot = {"schema_version": 2, "stage_routes": {"video_frame_evidence": ["rule.a"]}}
    p.prompt_set = SimpleNamespace(category="test", prompt_version="test")
    p.qwen = SimpleNamespace(analyze_image=Mock(return_value=valid()),
                             last_raw_response=Mock(return_value={"body": "original response"}))
    image = tmp_path / "sheet.png"
    image.write_bytes(b"sheet")
    job = {"sheet_path": image, "prompt": "Audit frozen rule.a",
           "sheet": {"segment_id": "segment:1", "ocr_chunks": [], "asr_chunks": []},
           "frames": [{"frame_id": "f1"}], "library_policy": {"id": "test", "title": "测试"}}
    return p, job


def failures(tmp_path):
    return [json.loads(path.read_text()) for path in sorted(tmp_path.rglob("failure.json"))]


@pytest.mark.parametrize("field", ["risk_level", "segment_level"])
@pytest.mark.parametrize("value", [[], {}])
@pytest.mark.parametrize("exhausted", [False, True])
def test_invalid_levels_use_one_contract_correction(setup, tmp_path, field, value, exhausted):
    p, job = setup
    invalid = valid()
    if field == "segment_level":
        invalid[field] = value
    else:
        invalid["visual_risks"] = [{"rule_id": "R01", "risk_level": value,
                                   "score": 60, "frame_ids": ["f1"], "reason": "risk", "risk_type": "test"}]
    p.qwen.analyze_image.side_effect = [copy.deepcopy(invalid), invalid if exhausted else valid()]
    if exhausted:
        with pytest.raises(AuditProviderCallError, match=f"invalid {field}") as caught:
            p._audit_review_sheet(job, authoritative_m3=True)
        assert len(caught.value.diagnostic_paths) == 4
    else:
        assert p._audit_review_sheet(job, authoritative_m3=True)["segment_score"] == 0
    assert p.qwen.analyze_image.call_count == 2
    records = failures(tmp_path)
    assert len(records) == (2 if exhausted else 1)
    assert records[0]["will_retry"] is True
    assert records[-1]["will_retry"] is (not exhausted)
    assert records[0]["parsed_response"] == invalid
    assert records[0]["phase"] == "contract_validation"


def test_response_persisted_before_validator_and_private(setup, tmp_path):
    p, job = setup
    original = p._validated_authoritative_visual_response
    def validate(value, **kwargs):
        path, = tmp_path.glob("video-diagnostics/video_review_requests/*.json")
        record = json.loads(path.read_text())
        assert record["status"] == "response_received"
        assert record["parsed_response"] == value
        assert record["raw_provider_response"] == {"body": "original response"}
        return original(value, **kwargs)
    p._validated_authoritative_visual_response = validate
    p._audit_review_sheet(job, authoritative_m3=True)
    path, = tmp_path.glob("video-diagnostics/video_review_requests/*.json")
    assert json.loads(path.read_text())["status"] == "validated"
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("phase", ["provider_call", "contract_validation"])
def test_unexpected_typeerror_saved_and_not_retried(setup, tmp_path, phase):
    p, job = setup
    error = TypeError("secret-in-exception")
    if phase == "provider_call":
        p.qwen.analyze_image.side_effect = error
    else:
        p._validated_authoritative_visual_response = Mock(side_effect=error)
    with pytest.raises(TypeError) as caught:
        p._audit_review_sheet(job, authoritative_m3=True)
    assert caught.value is error
    assert p.qwen.analyze_image.call_count == 1
    record, = failures(tmp_path)
    assert record["phase"] == phase
    assert record["error_type"] == "TypeError"
    assert record["raw_provider_response"] == {"body": "original response"}
    assert record["will_retry"] is False
    assert record["exception_chain"][0]["stack_frames"]
    assert "secret-in-exception" not in json.dumps(record)
    assert "secret-in-exception" not in str(module.job_store.log.call_args_list)
    assert all(Path(path).exists() for path in error.diagnostic_paths)
    image, = tmp_path.glob("video-diagnostics/video_review_failures/*/sheet.png")
    assert image.read_bytes() == b"sheet"
    assert image.stat().st_mode & 0o777 == 0o600


def test_diagnostic_write_and_logging_failures_preserve_original(setup, monkeypatch):
    p, job = setup
    error = TypeError("original")
    p.qwen.analyze_image.side_effect = error
    monkeypatch.setattr(Path, "mkdir", Mock(side_effect=OSError("disk full")))
    module.job_store.log.side_effect = OSError("logging unavailable")
    with pytest.raises(TypeError) as caught:
        p._audit_review_sheet(job, authoritative_m3=True)
    assert caught.value is error
    assert error.diagnostic_paths == []
    assert error.diagnostic_write_errors
    assert all(item["error_type"] == "OSError" for item in error.diagnostic_write_errors)


@pytest.mark.parametrize("error", [QwenProviderError("transport"),
                                    QwenContentBlockedError("blocked"), LeaseLostError("cancelled")])
def test_transport_blocking_and_cancellation_do_not_contract_retry(setup, tmp_path, error):
    p, job = setup
    p.qwen.analyze_image.side_effect = error
    with pytest.raises(type(error)) as caught:
        p._audit_review_sheet(job, authoritative_m3=True)
    assert caught.value is error
    assert p.qwen.analyze_image.call_count == 1
    record, = failures(tmp_path)
    assert record["will_retry"] is False


def test_real_parser_array_envelope_requires_correction(setup, tmp_path):
    p, job = setup
    client = QwenClient.__new__(QwenClient)
    envelope = client._parse_chat_json(ChatCompletionText("[]", {"model": "test"}))
    p.qwen.analyze_image.side_effect = [envelope, valid()]
    assert p._audit_review_sheet(job, authoritative_m3=True)["segment_score"] == 0
    assert p.qwen.analyze_image.call_count == 2
    record, = failures(tmp_path)
    assert record["parsed_response"] == envelope
    assert record["parsed_response"]["raw_response"] == "[]"
    assert record["will_retry"] is True


def test_valid_legacy_video_remains_single_call(setup):
    p, job = setup
    p.rule_snapshot = {}
    response = valid()
    response.update(risk_library_id="test", risk_library_label="测试")
    p.qwen.analyze_image.return_value = response
    result = p._audit_review_sheet(job, authoritative_m3=True)
    assert result["segment_score"] == 0
    assert p.qwen.analyze_image.call_count == 1


def test_failure_diagnostics_propagate_through_video_wrapper(setup, tmp_path):
    p, job = setup
    p.qwen.analyze_image.side_effect = TypeError("unexpected")
    try:
        p._audit_review_sheet(job, authoritative_m3=True)
    except TypeError as original:
        try:
            raise AuditProviderCallError("video audit failed") from original
        except AuditProviderCallError as wrapped:
            p._record_subject_failure("upload", "", SimpleNamespace(note_id="attachment:test"), wrapped)
            paths = original.diagnostic_paths
    record_path, = tmp_path.glob("video-diagnostics/post_failures/*.json")
    record = json.loads(record_path.read_text())
    assert record["diagnostic_paths"] == paths
    assert record["cause_types"] == ["AuditProviderCallError", "TypeError"]
    assert record["error_code"] == "post_audit_failed"


@pytest.mark.parametrize("upload", [False, True])
def test_review_profile_reaches_provider_and_contract_retry(setup, tmp_path, monkeypatch, upload):
    p, job = setup
    monkeypatch.setattr(module.settings, "qwen_contact_sheet_model", "platform-vision")
    monkeypatch.setattr(module.settings, "vl_image_max_side", 1024)
    if upload:
        job.update(review_model=module.UPLOAD_VIDEO_REVIEW_MODEL, review_image_max_side=1440)
    invalid = valid()
    invalid["segment_level"] = []
    p.qwen.analyze_image.side_effect = [invalid, valid()]
    p._audit_review_sheet(job, authoritative_m3=True)
    assert p.qwen.analyze_image.call_count == 2
    for call in p.qwen.analyze_image.call_args_list:
        assert call.kwargs["model"] == ("qwen3.8-max" if upload else "platform-vision")
        if upload:
            assert call.kwargs["image_max_side"] == 1440
        else:
            assert "image_max_side" not in call.kwargs
    for path in tmp_path.glob("video-diagnostics/video_review_requests/*.json"):
        trace = json.loads(path.read_text())
        assert trace["model"] == ("qwen3.8-max" if upload else "platform-vision")
        assert trace["image_max_side"] == (1440 if upload else 1024)
