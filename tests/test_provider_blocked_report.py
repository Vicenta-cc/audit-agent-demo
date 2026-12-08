import hashlib
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.audit_agent.manual_review import blocked_review_fields
from backend.investigation_creation.adapters import _public_audit_result
from backend.investigation_creation.worker import InvestigationWorker
from backend.reporting.errors import ReportValidationError
from backend.reporting.runtime import R31ReportRuntime
from backend.reporting.single_post_graph import SinglePostReportGraph
from hermes_m0.real_report_repository import PublishedReportRepository
from test_pass_report import seed_audit


def blocked_result():
    return {
        "decision": "review", "risk_level": "unknown", "risk_score": None,
        "audit_completion_status": "partial", "manual_review_required": True,
        "audit_gaps": [{"stage": "fusion_audit", "error_code": "audit_content_blocked",
                        "status": "unreviewed", "manual_review_required": True,
                        "reason": "private provider diagnostic"}],
    }


@pytest.mark.parametrize(("pending", "safe", "single"), [(10, 0, False), (2, 1, False), (1, 0, False), (1, 0, True)])
def test_blocked_report_can_be_published_and_reopened(tmp_path, pending, safe, single):
    source, store = seed_audit(
        tmp_path, verdicts=[("review", "unknown")] * pending + [("pass", "none")] * safe,
        comments=[{"comment_id": "media-only", "content": "", "audit_source": "local_empty",
                   "audit_status": "completed", "risk_score": 0, "risk_level": "none"}],
    )
    with sqlite3.connect(store.db_path) as conn:
        for key, raw in conn.execute("select id,result_json from audit_results where risk_level='unknown'").fetchall():
            record = json.loads(raw)
            record.update(blocked_result())
            conn.execute("update audit_results set result_json=? where id=?", (json.dumps(record), key))
    provider = Mock()
    provider.generate_structured.side_effect = AssertionError("stored results must be sufficient")
    runtime = R31ReportRuntime(store, graph_factory=SinglePostReportGraph) if single else R31ReportRuntime(store)
    published = runtime.generate(
        "new-search-task", source=source, model_client=provider,
        checkpoint_path=tmp_path / "checkpoints.sqlite3",
    )
    version = store.get_version(published.report_version_id)
    assert version["status"] == "published"
    assert "private provider diagnostic" not in version["body_markdown"]
    assert "待人工复核" in version["body_markdown"]
    assert "本次分析数据完整" not in version["body_markdown"]
    provider.generate_structured.assert_not_called()
    view = store.get_presentation_projection(published.report_version_id)
    assert view["statistics"]["pending_manual_review_posts"] == pending
    assert view["statistics"]["risk_assessed_posts"] == safe
    assert view["statistics"]["collected_posts"] == pending + safe
    assert view["statistics"]["risk_distribution"]["total"] == safe
    assert view["statistics"]["risk_level"]["none"] == safe
    assert view["statistics"]["independently_reviewed_comments"] == 0
    overview = "".join(view["investigation_summary"]["paragraphs"])
    assert f"风险未定、待人工复核 {pending} 条" in overview
    group = next(s for s in view["ordered_sections"] if s["presentation_kind"] == (
        "audit_samples" if single else "pending_post_analysis"
    ))
    posts = group["sample_posts"] if single else group["group_posts"]
    assert len(posts) == pending
    assert all(s["presentation_kind"] != "risk_post_analysis" for s in view["ordered_sections"])
    for post in posts:
        detail = store.get_presentation_post_detail(published.report_version_id, post_ref=post["post_ref"])
        assert detail["pending_manual_review"] and detail["risk_level"] == "unknown"
        assert detail["audit_gap_stages"] == ["整帖汇总审核"]
        assert detail["audit_source"]["task_id"] == "new-search-task"
    snapshot = store.get_source_snapshot(published.report_version_id)
    frozen_db = tmp_path / "published.sqlite3"
    with sqlite3.connect(store.db_path) as reader, sqlite3.connect(frozen_db) as output:
        reader.backup(output)
    repository = PublishedReportRepository.load(
        frozen_db, report_version_id=published.report_version_id,
        expected_database_sha256=hashlib.sha256(frozen_db.read_bytes()).hexdigest(),
        expected_content_hash=version["content_hash"], expected_snapshot_hash=snapshot["snapshot_hash"],
    )
    assert repository.comment_audit_coverage["completed"] == 0


@pytest.mark.parametrize("changes", [
    {"audit_completion_status": "completed"}, {"manual_review_required": False},
    {"risk_score": 0}, {"decision": "pass"}, {"audit_gaps": []},
    {"audit_gaps": [{"stage": "fusion_audit", "error_code": "network_error"}]},
])
def test_unverified_unknown_fails_worker_gate(monkeypatch, changes):
    import backend.investigation_creation.worker as implementation
    worker = object.__new__(InvestigationWorker)
    worker.execution_adapter = Mock()
    run = SimpleNamespace(job_id="test", confirmed_configuration={})
    execution = SimpleNamespace(geographic_plan=None, analyze_limit=1, auto_analyze=None, crawl_mode='search')
    monkeypatch.setattr(implementation, "parse_confirmed_configuration_snapshot",
                        lambda _: SimpleNamespace(schema_version="investigation-run-config-v5", execution=execution))
    valid = dict(blocked_result(), content_key="post")
    def state(result):
        return {"task_stats": {"ingested_count": 1, "completed_analysis_count": 1},
                "audit_results": [_public_audit_result(result)]}
    assert worker._completion_gate_failure(run, state=state(valid)) is None
    invalid = valid | changes
    assert not blocked_review_fields(invalid)
    assert worker._completion_gate_failure(run, state=state(invalid))[0] == "completed_audit_result_invalid"


def test_unexplained_unknown_cannot_publish(tmp_path):
    source, store = seed_audit(tmp_path, verdicts=[("review", "unknown")])
    with pytest.raises(ReportValidationError, match="supported decision and risk level"):
        R31ReportRuntime(store).generate("new-search-task", source=source, checkpoint_path=tmp_path / "checkpoints.sqlite3")
    with store._connect() as conn:
        assert conn.execute("select count(*) from report_versions where status='published'").fetchone()[0] == 0


def media_gap_result():
    return {
        'decision': 'review', 'risk_level': 'unknown', 'risk_score': None,
        'audit_completion_status': 'partial', 'manual_review_required': True,
        'comments': [{'comment_id': 'c1', 'content': '', 'audit_status': 'failed',
                      'media_audits': [{'resource_id': 'r1', 'audit_status': 'failed',
                                        'reason': 'decode_failed:private/local/path'}]}],
        'audit_gaps': [{'stage': 'comment_media', 'status': 'unreviewed',
                        'error_code': 'comment_media_incomplete', 'manual_review_required': True,
                        'failed_resources': 1, 'reason_counts': {'decode_failed': 1}}],
    }


def asr_gap_result(code="asr_request_timeout"):
    return {
        "decision": "review", "risk_level": "unknown", "risk_score": None,
        "audit_completion_status": "partial", "manual_review_required": True,
        "video_results": [{"index": 0, "transcript": {
            "text": "", "segments": [], "completion_status": "unreviewed", "error_code": code}}],
        "audit_gaps": [{"stage": "asr_transcription", "source": "video:1",
                        "error_code": code, "status": "unreviewed", "manual_review_required": True}],
    }


@pytest.mark.parametrize('gap_kind', ['media', 'fusion', 'asr_request_timeout', 'asr_connection_failed'])
@pytest.mark.parametrize('single', [False, True])
@pytest.mark.parametrize('known_risk', [False, True])
def test_partial_gap_can_publish_and_reopen_without_fabricated_risk(tmp_path, gap_kind, single, known_risk):
    source, store = seed_audit(tmp_path, verdicts=[('review', 'high' if known_risk else 'unknown')])
    with sqlite3.connect(store.db_path) as conn:
        for key, content_key, raw in conn.execute('select id,content_key,result_json from audit_results').fetchall():
            record = json.loads(raw)
            record['note_id'] = content_key
            record.update(media_gap_result())
            if gap_kind.startswith('asr_'):
                record.update(asr_gap_result(gap_kind))
            if known_risk:
                record.update(risk_level='high', risk_score=90)
            if gap_kind == 'fusion':
                note_id = record['note_id']
                record['audit_gaps'] = [{
                    'stage': 'fusion_audit', 'status': 'unreviewed',
                    'error_code': 'fusion_contract_invalid', 'manual_review_required': True,
                    'diagnostic_refs': [{'note_id': note_id, 'attempt': 2,
                        'error_code': 'fusion_contract_invalid', 'sha256': '1' * 64,
                        'path': f'assets/{note_id}/fusion_failures/attempt-2.json'}]}]
            conn.execute('update audit_results set result_json=? where id=?', (json.dumps(record), key))
    provider = Mock()
    provider.generate_structured.side_effect = AssertionError('partial report must use retained evidence')
    runtime = R31ReportRuntime(store, graph_factory=SinglePostReportGraph) if single else R31ReportRuntime(store)
    published = runtime.generate('new-search-task', source=source, model_client=provider,
                                 checkpoint_path=tmp_path / 'checkpoints.sqlite3')
    version = store.get_version(published.report_version_id)
    assert version['status'] == 'published'
    body = version['body_markdown']
    assert '供应商拦截' not in body and 'private/local/path' not in body
    assert '人工复核' in body
    assert '本次分析数据完整' not in body
    if gap_kind.startswith('asr_'):
        assert '语音未审' in body
    view = store.get_presentation_projection(published.report_version_id)
    assert view['statistics']['pending_manual_review_posts'] == (0 if known_risk else 1)
    assert view['statistics']['risk_assessed_posts'] == (1 if known_risk else 0)
    assert view['statistics']['risk_level']['none'] == 0
    if known_risk:
        assert view['statistics']['risk_level']['high'] == 1
        assert '未完成环节' in body
    snapshot = store.get_source_snapshot(published.report_version_id)
    frozen_db = tmp_path / 'published.sqlite3'
    with sqlite3.connect(store.db_path) as reader, sqlite3.connect(frozen_db) as output:
        reader.backup(output)
    repository = PublishedReportRepository.load(
        frozen_db, report_version_id=published.report_version_id,
        expected_database_sha256=hashlib.sha256(frozen_db.read_bytes()).hexdigest(),
        expected_content_hash=version['content_hash'], expected_snapshot_hash=snapshot['snapshot_hash'])
    assert repository is not None
    provider.generate_structured.assert_not_called()


@pytest.mark.parametrize('mutation', ['no_receipts', 'wrong_count', 'no_failure', 'wrong_reason'])
def test_media_unknown_requires_matching_failure_records(mutation):
    record = media_gap_result()
    assert blocked_review_fields(record)['pending_manual_review'] is True
    if mutation == 'no_receipts':
        record['comments'] = []
    elif mutation == 'wrong_count':
        record['audit_gaps'][0]['failed_resources'] = 2
    elif mutation == 'no_failure':
        record['comments'][0]['media_audits'][0]['audit_status'] = 'completed'
    else:
        record['audit_gaps'][0]['reason_counts'] = {'deadline': 1}
    assert not blocked_review_fields(record)


def test_known_risk_media_gap_keeps_grade_and_public_scope():
    record = media_gap_result() | {'risk_level': 'high', 'risk_score': 90}
    fields = blocked_review_fields(record)
    assert fields['audit_completion_status'] == 'partial'
    assert 'pending_manual_review' not in fields
    assert fields['audit_gap_details'][0]['resource_id'] == 'r1'
    assert 'private' not in json.dumps(fields)


@pytest.mark.parametrize('mutation', ['note_id', 'path', 'sha256', 'attempt', 'missing'])
def test_fusion_unknown_requires_same_post_diagnostic_reference(mutation):
    record = blocked_result() | {'note_id': 'post'}
    ref = dict(note_id='post', path='assets/post/fusion_failures/attempt-2.json',
               sha256='1' * 64, attempt=2, error_code='fusion_contract_invalid')
    record['audit_gaps'][0].update(error_code='fusion_contract_invalid', diagnostic_refs=[ref])
    assert blocked_review_fields(record)['pending_manual_review']
    if mutation == 'missing':
        record['audit_gaps'][0]['diagnostic_refs'] = []
    else:
        ref[mutation] = {'note_id': 'other', 'path': 'assets/post/../attempt-2.json',
                         'sha256': 'invalid', 'attempt': True}[mutation]
    assert not blocked_review_fields(record)


@pytest.mark.parametrize('result_factory', [media_gap_result, asr_gap_result])
def test_media_gap_passes_normal_completion_gate(monkeypatch, result_factory):
    import backend.investigation_creation.worker as implementation
    worker = object.__new__(InvestigationWorker)
    worker.execution_adapter = Mock()
    run = SimpleNamespace(job_id='test', confirmed_configuration={})
    execution = SimpleNamespace(geographic_plan=None, analyze_limit=1, auto_analyze=None, crawl_mode='search')
    monkeypatch.setattr(implementation, 'parse_confirmed_configuration_snapshot',
                        lambda _: SimpleNamespace(schema_version='investigation-run-config-v5', execution=execution))
    result = result_factory() | {'content_key': 'post', 'note_id': 'post'}
    state = {'task_stats': {'ingested_count': 1, 'completed_analysis_count': 1},
             'audit_results': [_public_audit_result(result)]}
    assert worker._completion_gate_failure(run, state=state) is None
    worker.execution_adapter.validate_selected_content_payloads.assert_called_once_with('test')


@pytest.mark.parametrize('mutation', ['no_video', 'wrong_source', 'wrong_code', 'completed',
                                     'no_speech', 'text', 'segments', 'duplicate', 'boolean_index'])
def test_asr_gap_requires_matching_unreviewed_transcript(mutation):
    record = asr_gap_result()
    assert blocked_review_fields(record)['pending_manual_review']
    video = record['video_results'][0]
    if mutation == 'no_video':
        record['video_results'] = []
    elif mutation == 'wrong_source':
        record['audit_gaps'][0]['source'] = 'video:2'
    elif mutation == 'wrong_code':
        video['transcript']['error_code'] = 'asr_connection_failed'
    elif mutation in {'completed', 'no_speech'}:
        video['transcript']['completion_status'] = mutation
    elif mutation == 'text':
        video['transcript']['text'] = 'unverified speech'
    elif mutation == 'segments':
        video['transcript']['segments'] = [{'text': 'unverified speech'}]
    elif mutation == 'duplicate':
        record['video_results'].append(dict(video))
    else:
        video['index'] = False
    assert not blocked_review_fields(record)
