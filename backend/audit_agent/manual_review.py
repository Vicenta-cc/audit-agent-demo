"""Public partial-audit labels derived from persisted stage evidence."""
from collections import Counter
from pathlib import PurePosixPath
import re


BLOCKED_STAGE_LABELS = {
    "fusion_audit": "整帖汇总审核",
    "image_audit": "图片审核",
    "video_segment_audit": "视频片段审核",
    "ocr_extraction": "图像文字识别",
    "asr_transcription": "语音转写",
    "asr_translation": "语音翻译",
    "post_translation": "作品翻译",
    "comment_media": "评论图片及动图审核",
}


def _comment_media_failures(result, gap):
    failures = {}
    for comment in result.get("comments") or []:
        if not isinstance(comment, dict) or not comment.get("comment_id"):
            continue
        for media in comment.get("media_audits") or []:
            if not isinstance(media, dict) or media.get("audit_status") == "completed":
                continue
            resource = media.get("resource_id")
            reason = media.get("reason")
            if not isinstance(resource, str) or not resource or not isinstance(reason, str) or not reason:
                continue
            key = (str(comment["comment_id"]), resource)
            failures[key] = reason.split(":", 1)[0][:60]
    counts = dict(Counter(failures.values()))
    if (type(gap.get("failed_resources")) is not int or gap["failed_resources"] <= 0
            or gap["failed_resources"] != len(failures)
            or gap.get("reason_counts") != dict(sorted(counts.items()))):
        return []
    labels = {"decode_failed": "图片解码失败", "download_failed": "图片下载失败",
              "deadline": "附件审核超时", "request_budget": "附件审核重试次数已用尽",
              "unsupported_comment_media": "不支持的图片格式"}
    return [{"stage": "评论图片及动图审核", "comment_id": comment, "resource_id": resource,
             "reason": labels.get(reason, "附件未完成审核")}
            for (comment, resource), reason in failures.items()]


def _has_fusion_diagnostics(result, gap):
    refs = gap.get("diagnostic_refs")
    note_id = result.get("note_id")
    if not isinstance(note_id, str) or not note_id or not isinstance(refs, list) or not refs:
        return False
    for ref in refs:
        if not isinstance(ref, dict):
            return False
        path = ref.get("path")
        if (ref.get("note_id") != note_id or ref.get("error_code") != "fusion_contract_invalid"
                or type(ref.get("attempt")) is not int or ref["attempt"] < 1
                or not isinstance(ref.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])
                or not isinstance(path, str)):
            return False
        parts = PurePosixPath(path).parts
        if (len(parts) != 4 or parts[:3] != ("assets", note_id, "fusion_failures")
                or ".." in parts or not parts[3].endswith(".json")):
            return False
    return True


def blocked_review_fields(result: dict) -> dict:
    if not (
        result.get("decision") in {"review", "reject"}
        and result.get("risk_level") in {"unknown", "low", "medium", "high"}
        and result.get("audit_completion_status") == "partial"
        and result.get("manual_review_required") is True
        and isinstance(result.get("audit_gaps"), list)
    ):
        return {}
    unknown = result["risk_level"] == "unknown"
    if unknown and (result["decision"] != "review" or result.get("risk_score") is not None):
        return {}
    stages, details = [], []
    for gap in result["audit_gaps"]:
        if not isinstance(gap, dict) or not (
            gap.get("status") == "unreviewed" and gap.get("manual_review_required") is True
        ):
            continue
        stage, code = gap.get("stage"), gap.get("error_code")
        if not isinstance(stage, str) or stage not in BLOCKED_STAGE_LABELS:
            continue
        if code == "audit_content_blocked" and stage != "comment_media":
            detail = [{"stage": BLOCKED_STAGE_LABELS[stage], "reason": "模型供应商内容安全检查拦截"}]
        elif code == "comment_media_incomplete" and stage == "comment_media":
            detail = _comment_media_failures(result, gap)
        elif code == "fusion_contract_invalid" and stage == "fusion_audit" and _has_fusion_diagnostics(result, gap):
            detail = [{"stage": BLOCKED_STAGE_LABELS[stage], "reason": "综合研判输出校验失败，未形成有效融合结论"}]
        elif stage == "asr_transcription" and code in {"asr_request_timeout", "asr_connection_failed"}:
            # Match the gap to its persisted video result. A bare unknown/partial
            # flag must never turn an unexplained failure into a publishable report.
            videos = [video for video in result.get("video_results") or []
                      if isinstance(video, dict) and type(video.get("index")) is int
                      and video["index"] >= 0 and gap.get("source") == f"video:{video['index'] + 1}"]
            transcript = videos[0].get("transcript") if len(videos) == 1 else None
            if not (isinstance(transcript, dict) and transcript.get("completion_status") == "unreviewed"
                    and transcript.get("error_code") == code and transcript.get("text") == ""
                    and transcript.get("segments") == []):
                continue
            reason = "语音转写请求超时" if code == "asr_request_timeout" else "语音转写连接失败"
            detail = [{"stage": BLOCKED_STAGE_LABELS[stage], "source": gap["source"],
                       "reason": reason + "，请求重试已结束；语音未审，需人工复核"}]
        else:
            continue
        if not detail:
            continue
        label = BLOCKED_STAGE_LABELS[stage]
        if label not in stages:
            stages.append(label)
        details.extend(detail)
    if not stages:
        return {}
    return {"audit_completion_status": "partial", "manual_review_required": True,
            "audit_gap_stages": stages, "audit_gap_details": details,
            **({"pending_manual_review": True} if unknown else {})}


def is_pending_report_review(finding: dict) -> bool:
    """Recognize the marker emitted from persisted evidence by blocked_review_fields."""
    return (
        finding.get("decision") == "review"
        and finding.get("risk_level") == "unknown"
        and finding.get("pending_manual_review") is True
        and bool(finding.get("audit_gap_stages"))
    )
