"""Real contract failures must retain prior results and a verifiable gap."""
import hashlib
import json
from unittest.mock import Mock

import pytest

from backend.audit_agent import pipeline as module
from backend.audit_agent.ingestion import AuditResultStore
from backend.audit_agent.pipeline import AuditProviderCallError, FusionAuditContractError
from backend.audit_agent.manual_review import blocked_review_fields
from test_partial_media_content_blocks import pipeline, setup_provider
from test_comment_alias_and_failure_isolation import subject


def malformed_fusion():
    # Exact evidence shape returned by both real failed calls on 2026-12-07.
    return {"schema_version": "audit_fusion_v4", "content_title": "抖音评论区实用表情包合集",
            "summary": "主帖分享日常搞笑表情包；1条评论媒体审核失败，无法确认风险。",
            "decision_suggestion": "review", "risk_level_suggestion": "low",
            "primary_risk": "", "categories": [],
            "evidence_items": [{"evidence_id": "text:title"}, {"evidence_id": "text:desc"}],
            "rule_matches": []}


@pytest.mark.parametrize('known_risk', [False, True])
def test_real_invalid_fusion_retains_comment_results_and_reportable_gap(pipeline, tmp_path, monkeypatch, known_risk):
    p = pipeline
    monkeypatch.setattr(module.settings, 'fusion_timeout_retries', 1)
    setup_provider(p, bad_sheets=())
    s = subject('7215061657788173623')
    s.comments = [{'comment_id': 'c1', 'content': '汉族都是垃圾' if known_risk else '正常评论'}]
    rule = 'ethnic.group_stereotype_and_derogation'
    comment_code = next(code for code, rid in p._comment_rule_code_mapping().items() if rid == rule)
    comment = {'id': 'C01', 's': 60 if known_risk else 0, 'risk_level': 'medium' if known_risk else 'none'}
    if known_risk:
        comment.update(lib='ethnic', t='ethnic.content_attack', rule_id=comment_code,
                       rb='群体侮辱', q='汉族都是垃圾')
    p.qwen.audit_text = Mock(side_effect=[{'comments': [comment]}, malformed_fusion(), malformed_fusion()])
    result = p._analyze_subject_with_capacity(s)
    assert p.qwen.audit_text.call_count == 3
    assert result['comments'][0]['audit_status'] == 'completed'
    assert result['audit_completion_status'] == 'partial'
    assert result['decision'] == 'review'
    assert result['risk_level'] == ('medium' if known_risk else 'unknown')
    assert '被供应商拦截' not in result['summary']
    gap = next(g for g in result['audit_gaps'] if g['stage'] == 'fusion_audit')
    assert gap['error_code'] == 'fusion_contract_invalid'
    assert [r['attempt'] for r in gap['diagnostic_refs']] == [1, 2]
    for ref in gap['diagnostic_refs']:
        path = tmp_path / p.job_id / ref['path']
        assert hashlib.sha256(path.read_bytes()).hexdigest() == ref['sha256']
        assert json.loads(path.read_text())['parsed_response']['rule_matches'] == []
    # Never reuse malformed model evidence as validated facts.
    assert all(x['evidence_id'].startswith('comment:') for x in result['evidence_items'])
    if known_risk:
        assert result['evidence_items'] and result['rule_matches']
        assert all(x['rule_id'] == rule for x in result['evidence_items'])
    assert 'fusion_audit' not in result['model_provenance']['completed_modalities']
    assert not (tmp_path / p.job_id / 'post_failures').exists()
    stored = AuditResultStore(tmp_path / 'results.sqlite3').upsert_result(
        job_id=p.job_id, platform='dy', content_key=s.note_id, result=result)
    fields = blocked_review_fields(stored)
    assert fields['audit_gap_stages']
    if not known_risk:
        assert fields['pending_manual_review'] is True


@pytest.mark.parametrize('error', [RuntimeError('ordinary bug'), InterruptedError('cancel'),
                                   AuditProviderCallError('authentication failure'),
                                   FusionAuditContractError('no recorded diagnostic')])
def test_other_errors_do_not_become_partial_fusion(pipeline, error):
    with pytest.raises(type(error)):
        pipeline._record_audit_gap(error, stage='fusion_audit', label='融合')
    assert not pipeline._audit_gaps
