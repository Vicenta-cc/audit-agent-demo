"""ASR transport exhaustion must not discard usable visual/comment evidence."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests
from websockets.exceptions import ConnectionClosedError

from backend.audit_agent.ingestion import AuditResultStore
from backend.audit_agent.manual_review import blocked_review_fields
from backend.audit_agent.pipeline import AuditProviderCallError, AuditProviderUnavailableError
from backend.audit_agent.xfyun_asr import XfyunAPIError
from backend.reporting.runtime import R31ReportRuntime
from test_comment_alias_and_failure_isolation import subject
from test_partial_media_content_blocks import pipeline, setup_provider
from test_pass_report import seed_audit
from test_fusion_comment_boundary import response
from test_xfyun_asr import client


def video_subject(tmp_path):
    s = subject("7679055422275255460")
    video = tmp_path / "video.mp4"
    video.write_bytes(b"test-only media")
    s.local_video_paths = [str(video)]
    s.comments = [{"comment_id": "c1", "content": "正常评论"}]
    return s


def configure_audio(p, tmp_path, transcribe):
    p._validate_authoritative_asr_configuration = Mock()
    p.audio = SimpleNamespace(extract_audio=Mock(return_value=tmp_path / "audio.wav"),
                              transcribe=transcribe)


@pytest.mark.parametrize("error,code", [
    (TimeoutError("private endpoint"), "asr_request_timeout"),
    (ConnectionResetError("private endpoint"), "asr_connection_failed"),
    (requests.Timeout("private endpoint"), "asr_request_timeout"),
    (requests.ConnectionError("private endpoint"), "asr_connection_failed"),
    (ConnectionClosedError(None, None), "asr_connection_failed"),
])
def test_asr_exhaustion_continues_visual_comments_fusion(pipeline, tmp_path, error, code):
    p = pipeline
    calls = setup_provider(p, bad_sheets=())
    configure_audio(p, tmp_path, Mock(side_effect=error))
    result = p._analyze_subject_with_capacity(video_subject(tmp_path))
    p.audio.transcribe.assert_called_once()  # retries belong to the client
    p._assert_authoritative_provider_healthy()
    assert sorted(calls) == [1, 2]
    assert result["comments"][0]["audit_status"] == "completed"
    assert p.qwen.audit_text.call_count == 2  # comments and normal fusion
    assert result["decision"] == "review" and result["risk_level"] == "unknown"
    assert result["risk_score"] is None and not result["has_risk"]
    assert result["audit_completion_status"] == "partial"
    assert result["evidence_items"] == [] and result["rule_matches"] == []
    assert result["audit_gaps"][0]["error_code"] == code
    assert result["model_provenance"]["incomplete_stages"] == ["asr_transcription"]
    assert "vision" in result["model_provenance"]["completed_modalities"]
    assert "asr" not in result["model_provenance"]["completed_modalities"]
    for call in p.qwen.analyze_image.call_args_list:
        assert '"asr_completion_status":"unreviewed"' in call.args[1]
        assert '语音未审' in call.args[1]
    fusion_prompt = p.qwen.audit_text.call_args_list[-1].args[0]
    assert code in fusion_prompt and "不补造缺失阶段的判断" in fusion_prompt
    receipts = list((tmp_path / p.job_id / "audit_gaps").glob("*.json"))
    assert len(receipts) == 1
    assert json.loads(receipts[0].read_text())["action"] == "skip_unit"
    assert not (tmp_path / p.job_id / "post_failures").exists()
    stored = AuditResultStore(tmp_path / "results.sqlite3").upsert_result(
        job_id=p.job_id, platform="dy", content_key=result["note_id"], result=result)
    fields = blocked_review_fields(stored)
    assert fields["pending_manual_review"] is True
    assert "语音未审" in fields["audit_gap_details"][0]["reason"]
    assert "private endpoint" not in json.dumps(fields)


@pytest.mark.parametrize("recovers", [False, True])
def test_existing_xfyun_retry_budget_is_used_once(pipeline, tmp_path, recovers):
    p = pipeline
    setup_provider(p, bad_sheets=())
    value = client()
    value.request_retries = 2
    success = {"text": "", "segments": [], "provider": "xfyun"}
    value._transcribe_chunk = AsyncMock(side_effect=[TimeoutError(), TimeoutError(),
                                                     success if recovers else TimeoutError()])
    configure_audio(p, tmp_path, value._transcribe_chunk_with_retry)
    result = p._analyze_subject_with_capacity(video_subject(tmp_path))
    assert value._transcribe_chunk.await_count == 3
    assert result["audit_completion_status"] == ("completed" if recovers else "partial")
    assert result["risk_level"] == ("none" if recovers else "unknown")
    assert bool(result["audit_gaps"]) is not recovers


@pytest.mark.parametrize("error", [
    PermissionError("local file"), OSError(28, "disk full"), FileNotFoundError("audio"),
    InterruptedError("cancel"), RuntimeError("lease lost"), XfyunAPIError("authentication failed"),
    requests.exceptions.SSLError("certificate"), requests.exceptions.ProxyError("proxy auth"),
    AuditProviderUnavailableError("missing configuration"),
])
def test_other_failures_are_not_downgraded(pipeline, tmp_path, error):
    p = pipeline
    setup_provider(p, bad_sheets=())
    configure_audio(p, tmp_path, Mock(side_effect=error))
    expected = InterruptedError if isinstance(error, InterruptedError) else (AuditProviderCallError, AuditProviderUnavailableError)
    with pytest.raises(expected) as caught:
        p._analyze_subject_with_capacity(video_subject(tmp_path))
    if isinstance(error, InterruptedError):
        assert caught.value is error
    assert not p._audit_gaps
    p.qwen.analyze_image.assert_not_called()


@pytest.mark.parametrize("phase", ["configuration", "extraction", "translation", "persistence"])
def test_timeouts_outside_transcribe_do_not_become_asr_gaps(pipeline, tmp_path, phase):
    p = pipeline
    setup_provider(p, bad_sheets=())
    configure_audio(p, tmp_path, Mock(return_value={"text": "hello", "segments": [], "provider": "test"}))
    failure = Mock(side_effect=TimeoutError("outside transcribe"))
    if phase == "configuration":
        p._validate_authoritative_asr_configuration = failure
    elif phase == "extraction":
        p.audio.extract_audio = failure
    elif phase == "translation":
        p._translate_transcript_if_needed = failure
    else:
        p._persist_asr_raw = failure
    with pytest.raises(AuditProviderCallError):
        p._analyze_subject_with_capacity(video_subject(tmp_path))
    assert not p._audit_gaps


def test_cancellation_propagates_without_partial_result(pipeline, tmp_path):
    setup_provider(pipeline, bad_sheets=())
    configure_audio(pipeline, tmp_path, Mock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        pipeline._analyze_subject_with_capacity(video_subject(tmp_path))
    assert not pipeline._audit_gaps
    pipeline.qwen.analyze_image.assert_not_called()


def test_next_post_does_not_inherit_asr_failure(pipeline, tmp_path):
    p = pipeline
    setup_provider(p, bad_sheets=())
    configure_audio(p, tmp_path, Mock(side_effect=[TimeoutError(),
        {"text": "", "segments": [], "provider": "test"}]))
    s = video_subject(tmp_path)
    assert p._analyze_subject_with_capacity(s)["audit_completion_status"] == "partial"
    s.note_id = "next-post"
    result = p._analyze_subject_with_capacity(s)
    assert result["audit_completion_status"] == "completed" and not result["audit_gaps"]
    assert result["video_results"][0]["transcript"]["completion_status"] == "no_speech"


@pytest.mark.parametrize("known_risk", [False, True])
def test_asr_partial_result_flows_into_real_report(pipeline, tmp_path, known_risk):
    p = pipeline
    setup_provider(p, bad_sheets=())
    configure_audio(p, tmp_path, Mock(side_effect=TimeoutError("ASR exhausted")))
    s = video_subject(tmp_path)
    s.platform = "dy"
    s.note_id = "10001"
    s.author = {"nickname": "生活记录者", "sec_uid": "stable-author"}
    s.comments[0]["user"] = {"nickname": "评论用户", "sec_uid": "stable-commenter"}
    if known_risk:
        s.comments[0]["content"] = "汉族都是垃圾"
        rule = "ethnic.group_stereotype_and_derogation"
        code = next(code for code, rid in p._comment_rule_code_mapping().items() if rid == rule)
        p.qwen.audit_text.side_effect = [
            {"comments": [{"id": "C01", "s": 60, "risk_level": "medium", "lib": "ethnic",
                           "t": "ethnic.content_attack", "rule_id": code,
                           "rb": "群体侮辱", "q": "汉族都是垃圾"}]},
            response(["comment:c1"], "medium"),
        ]
    result = p._analyze_subject_with_capacity(s)
    assert p.qwen.audit_text.call_count == 2
    assert result["model_provenance"]["incomplete_stages"] == ["asr_transcription"]
    assert result["risk_level"] == ("medium" if known_risk else "unknown")
    if known_risk:
        assert result["risk_score"] == 60 and result["has_risk"]
        assert result["comments"][0]["audit_status"] == "completed"
        assert result["comments"][0]["rule_id"] == rule
        assert result["evidence_items"] and result["rule_matches"]
        assert all(item["primary_modality"] == "comment" for item in result["evidence_items"])
        assert all(item["rule_id"] == rule for item in result["evidence_items"])
    source, store = seed_audit(tmp_path, verdicts=[("review", result["risk_level"])])
    # Use the real pipeline output, rather than a constructed partial verdict.
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("update audit_results set result_json=?,decision=?,risk_level=?",
                     (json.dumps(result), result["decision"], result["risk_level"]))
    published = R31ReportRuntime(store).generate(
        "new-search-task", source=source, checkpoint_path=tmp_path / "report-checkpoints.sqlite3")
    version = store.get_version(published.report_version_id)
    assert version["status"] == "published" and "语音未审" in version["body_markdown"]
    view = store.get_presentation_projection(published.report_version_id)
    assert view["statistics"]["pending_manual_review_posts"] == (0 if known_risk else 1)
    assert view["statistics"]["risk_level"]["none"] == 0
    if known_risk:
        assert view["statistics"]["risk_level"]["medium"] == 1
