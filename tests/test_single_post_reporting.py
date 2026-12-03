"""Real frozen single-post configurations, task evidence and immutable reports."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.audit_agent.ingestion import IngestionStore, AuditResultStore, SelectedContentPayloadUnavailableError
from backend.audit_agent.scoped_selection import digest
from backend.investigation_creation.contracts import InvestigationTaskParameters
from backend.investigation_creation.worker import InvestigationWorker
from backend.reporting.integration_source import CanonicalReportSource, build_immutable_snapshot
from backend.reporting.store import ReportStore
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_single_post_freezing import freeze_stack, detail_draft, A
from test_temporary_ruleset_execution import adapter, command
from test_unified_draft_configuration import P
from test_triage_media_ingestion import source
from test_pass_report import seed_audit, legacy_pass_runtime


@pytest.fixture
def reporting(freeze_stack, content, tmp_path, monkeypatch):
    stack = freeze_stack
    create_session = stack['conversation'].create_session
    from uuid import uuid4
    monkeypatch.setattr(stack['conversation'], 'create_session',
        lambda **kwargs: create_session(**{**kwargs, 'workspace_key': str(uuid4())}))
    stack['app_service'].resource_service.task_settings.save(InvestigationTaskParameters(collect_media=False), 0)
    execution = adapter(stack, ingestion_store=IngestionStore(stack['resource_db']),
                        audit_result_store=AuditResultStore(stack['resource_db']))
    ingestion = execution.ingestion_store
    results = execution.audit_result_store
    reports = ReportStore(stack['resource_db'])
    def make(comment='old', likes=1, formal=False, media=False, captured_ms=None):
        if media:
            stack['app_service'].resource_service.task_settings.save(InvestigationTaskParameters(collect_media=True), 1)
        _, draft = detail_draft(stack, content, formal)
        preview = stack['app_service'].get_confirmation_preview(draft.id, principal=P)
        run = stack['app_service'].confirm_and_queue(command(draft, key=draft.id).model_copy(
            update={'expected_task_settings_revision': preview.task_settings_revision}), principal=P)
        job = execution.ensure_job(run)
        claimed = stack['creation_store'].claim_next('reporting-fixture')
        assert claimed.id == run.id
        run = stack['creation_store'].bind_job(run.id, claimed.claim_token, job)
        verified = execution.verify_run_job(run)
        key = A.rsplit('/', 1)[-1]
        ingestion.bind_task_scope(job, 'dy', key)
        item = dict(aweme_id=key, desc=comment + ' description', title=comment + ' title',
            aweme_type=0, video_download_url='https://example.invalid/video.mp4', liked_count=str(likes),
            comment_count=10, share_count='2', collection_route_provenance=source(job))
        if captured_ms is not None:
            item['last_modify_ts'] = captured_ms
        item['triage_media_binding'] = dict(job_id=job, platform='dy', content_key=key,
            content_digest=digest(item), source_dir='detail_attempts/one')
        comments = [dict(aweme_id=key, comment_id=comment, content=comment)]
        folder = tmp_path / job
        folder.mkdir()
        batch = folder / 'batch.json'
        batch.write_text(json.dumps(dict(task_id=job, platform='dy', items=[item], comments=comments)))
        ref, = ingestion.ingest_batch(batch, folder / 'raw')
        assert ingestion.claim_content_for_analysis(job, 'dy', key, analyze_limit=1) is True
        result = results.upsert_result(job_id=job, platform='dy', content_key=key, content_id=ref['content_id'],
            audit_config_revision_id=verified['_verified_audit_config_revision_id'], result=dict(
                title=item['title'], desc=item['desc'], note_id=key, url=A,
                author={'nickname': 'example', 'sec_uid': 'author'}, decision='pass', risk_level='none',
                summary='No detected risk in reviewed text.', audit_completion_status='completed', evidence_items=[], video_results=[],
                comments=[dict(comments[0], audit_status='completed', risk_level='none')]))
        ingestion.mark_content_status('dy', key, 'completed', task_id=job, audit_result_id=result['id'])
        execution.job_store.update(job, status='completed', crawl_status='completed', analysis_status='completed')
        report_source = CanonicalReportSource(stack['resource_db'], tmp_path, task_id=job, verified_execution=verified)
        return SimpleNamespace(job=job, run=run, ref=ref, result=result, configuration=verified, source=report_source)
    worker = InvestigationWorker.__new__(InvestigationWorker)
    worker.execution_adapter = execution
    return SimpleNamespace(make=make, execution=execution, ingestion=ingestion, results=results,
        reports=reports, worker=worker, root=tmp_path)


@pytest.mark.parametrize('formal', [False, True])
def test_report_freezes_current_capture_and_actual_analysis_range(reporting, formal):
    s = reporting.make(formal=formal, likes=0)
    assert reporting.worker._completion_gate_failure(s.run) is None
    snapshot = build_immutable_snapshot(s.source, s.job)
    evidence = snapshot.posts[0].payload['investigation_evidence']
    assert evidence['target_url'] == A
    assert evidence['interactions'] == dict(like_count=0, comment_count=10, collect_count=None, share_count=2)
    assert evidence['collected_comment_count'] == 1
    assert evidence['analysis_scope'] == dict(text_and_comments=True, media_requested=False, video_audited=False)
    assert evidence['collection_scope']['collect_media'] is False
    assert snapshot.posts[0].payload['comments'][0]['content'] == 'old'


@pytest.mark.parametrize('server_timezone', ['UTC', 'Asia/Shanghai', 'America/New_York'])
def test_capture_time_uses_crawler_epoch_not_naive_database_time(reporting, monkeypatch, server_timezone):
    import time
    s = reporting.make(captured_ms=1796272180057)
    with reporting.ingestion._connect() as db:
        db.execute('UPDATE task_contents SET created_at=? WHERE task_id=?',
                   ('2026-12-03T12:31:22', s.job))
    with monkeypatch.context() as patch:
        patch.setenv('TZ', server_timezone)
        time.tzset()
        try:
            snapshot = build_immutable_snapshot(s.source, s.job)
        finally:
            patch.undo()
            time.tzset()
    post = snapshot.posts[0].payload
    assert post['captured_at'] == '2026-12-03T04:29:40Z'
    assert post['investigation_evidence']['captured_at'] == post['captured_at']


@pytest.mark.parametrize('captured_ms', [None, 0, -1, True, 'invalid', 1.5, 10**30])
def test_missing_or_invalid_capture_epoch_does_not_invent_utc_time(reporting, captured_ms):
    s = reporting.make(captured_ms=captured_ms)
    snapshot = build_immutable_snapshot(s.source, s.job)
    post = snapshot.posts[0].payload
    assert post['captured_at'] == ''
    assert post['investigation_evidence']['captured_at'] == ''


def test_two_reports_keep_distinct_comments_and_snapshot_bytes(reporting):
    first = reporting.make('old', 3)
    runtime = legacy_pass_runtime(reporting.reports)
    published = runtime.generate(first.job, source=first.source, model_client=None,
        checkpoint_path=reporting.root / 'first-checkpoint.sqlite3')
    before = reporting.reports.load_immutable_snapshot(published.report_version_id)
    first_bytes = Path(first.ref['raw_item_path']).read_bytes()
    second = reporting.make('new', 9)
    next_report = runtime.generate(second.job, source=second.source, model_client=None,
        checkpoint_path=reporting.root / 'second-checkpoint.sqlite3')
    after = reporting.reports.load_immutable_snapshot(published.report_version_id)
    current = reporting.reports.load_immutable_snapshot(next_report.report_version_id)
    assert before == after
    assert Path(first.ref['raw_item_path']).read_bytes() == first_bytes
    assert after.posts[0].payload['comments'][0]['content'] == 'old'
    assert current.posts[0].payload['comments'][0]['content'] == 'new'
    assert current.posts[0].payload['investigation_evidence']['interactions']['like_count'] == 9
    detail = reporting.reports.get_presentation_post_detail(next_report.report_version_id, post_ref='post-001')
    assert detail['investigation_evidence']['collected_comment_count'] == 1
    assert detail['investigation_evidence']['analysis_scope']['video_audited'] is False
    # Use the same verified, immutable repository as report question answering.
    from backend.reporting.sqlite_snapshot import sqlite_snapshot
    from hermes_m0.real_report_repository import PublishedReportRepository
    with sqlite_snapshot(reporting.reports.db_path) as (database, database_hash):
        for receipt, expected in ((published, 'old'), (next_report, 'new')):
            version = reporting.reports.get_version(receipt.report_version_id)
            frozen = reporting.reports.get_source_snapshot(receipt.report_version_id)
            repository = PublishedReportRepository.load(database, report_version_id=receipt.report_version_id,
                expected_database_sha256=database_hash, expected_content_hash=version['content_hash'],
                expected_snapshot_hash=frozen['snapshot_hash'])
            assert [comment.text for comment in repository.comments_for_federation(
                repository.snapshot.post_ids[0])] == [expected]


@pytest.mark.parametrize('damage', ['missing_file', 'empty_path', 'foreign_task', 'old_comment', 'old_revision', 'missing_comments', 'foreign_media'])
def test_missing_or_stale_evidence_blocks_gate_and_report(reporting, damage):
    s = reporting.make()
    path = Path(s.ref['raw_item_path'])
    if damage == 'missing_file':
        path.unlink()
    elif damage == 'empty_path':
        with reporting.ingestion._connect() as db:
            db.execute("UPDATE task_contents SET raw_item_path='' WHERE task_id=?", (s.job,))
    elif damage == 'foreign_media':
        with reporting.ingestion._connect() as db:
            db.execute('UPDATE task_contents SET use_context_json=? WHERE task_id=?',
                (json.dumps({'media_source_task_id': 'another-task'}), s.job))
    elif damage in {'foreign_task', 'missing_comments'}:
        payload = json.loads(path.read_text())
        if damage == 'foreign_task':
            payload['task_id'] = 'another-task'
        else:
            payload.pop('comments')
        path.write_text(json.dumps(payload))
    else:
        with reporting.results._connect() as db:
            if damage == 'old_revision':
                db.execute("UPDATE audit_results SET audit_config_revision_id='old' WHERE id=?", (s.result['id'],))
            else:
                result = dict(s.result)
                result['comments'] = [dict(comment_id='historical', content='old other evidence')]
                db.execute('UPDATE audit_results SET result_json=? WHERE id=?', (json.dumps(result), s.result['id']))
    assert reporting.worker._completion_gate_failure(s.run) is not None
    with pytest.raises((ValueError, OSError, SelectedContentPayloadUnavailableError)):
        build_immutable_snapshot(s.source, s.job)


def test_unverified_detail_source_cannot_generate_report(reporting):
    s = reporting.make()
    with pytest.raises(ValueError, match='verified frozen Run'):
        build_immutable_snapshot(CanonicalReportSource(s.source.db_path, s.source.outputs_dir), s.job)


def test_ordinary_report_does_not_gain_single_post_fields(tmp_path):
    source, _ = seed_audit(tmp_path)
    snapshot = build_immutable_snapshot(source, 'new-search-task')
    assert 'investigation_evidence' not in snapshot.posts[0].payload


@pytest.mark.parametrize('audio,visual,gaps,expected', [
    ('completed', 'completed', [], True), ('no_audio_track', 'completed', [], True),
    ('failed', 'completed', [], False), ('completed', 'missing', [], False),
    ('completed', 'empty', [], False), ('completed', 'unreviewed', [], False),
    ('completed', 'no_library_reviews', [], False),
    ('completed', 'completed', [{'stage': 'video_segment_audit'}], False),
])
def test_video_review_scope_uses_actual_result(reporting, audio, visual, gaps, expected):
    s = reporting.make(media=True)
    video = {'transcript': {'completion_status': audio}}
    if visual != 'missing':
        video['segment_reviews'] = [] if visual == 'empty' else [{
            'analysis': {'audit_status': 'completed' if visual == 'no_library_reviews' else visual},
            'library_reviews': [] if visual == 'no_library_reviews' else [{'audit_status': visual}],
        }]
    result = {**s.result, 'video_results': [video], 'audit_gaps': gaps}
    with reporting.results._connect() as db:
        db.execute('UPDATE audit_results SET result_json=? WHERE id=?', (json.dumps(result), s.result['id']))
    snapshot = build_immutable_snapshot(s.source, s.job)
    assert snapshot.posts[0].payload['investigation_evidence']['analysis_scope']['video_audited'] is expected


def test_report_adapter_forwards_verified_source_only_for_detail(reporting, monkeypatch):
    from backend.investigation_creation.adapters import R31ReportAdapter
    s = reporting.make()
    captured = {}
    def generate(task_id, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(report_version_id='published')
    adapter = R31ReportAdapter(store=reporting.reports, runtime=SimpleNamespace(generate=generate))
    monkeypatch.setattr(adapter, 'verify_published', lambda *a, **kw: None)
    assert adapter.generate(s.job, on_generation_started=lambda *a: None,
        verified_configuration=s.configuration) == 'published'
    assert captured['source'].single_post_configuration(s.job) == s.configuration
    captured.clear()
    adapter.generate('ordinary', on_generation_started=lambda *a: None)
    assert 'source' not in captured


@pytest.mark.parametrize('damage', ['comment_failed', 'fusion_blocked'])
def test_partial_audit_does_not_claim_text_and_comments_completed(reporting, damage):
    s = reporting.make()
    result = dict(s.result, audit_completion_status='partial')
    if damage == 'comment_failed':
        result['comments'][0]['audit_status'] = 'failed'
    else:
        result['audit_gaps'] = [{'stage': 'fusion_audit', 'status': 'unreviewed'}]
    with reporting.results._connect() as db:
        db.execute('UPDATE audit_results SET result_json=? WHERE id=?', (json.dumps(result), s.result['id']))
    snapshot = build_immutable_snapshot(s.source, s.job)
    assert snapshot.posts[0].payload['investigation_evidence']['analysis_scope']['text_and_comments'] is False


def test_report_adapter_resumes_failure_before_source_snapshot(reporting, monkeypatch):
    from backend.investigation_creation.adapters import R31ReportAdapter
    from backend.reporting.pass_graph import PassReportGraph
    from backend.audit_agent.config import settings
    s = reporting.make()
    monkeypatch.setattr(settings, 'data_dir', reporting.root / 'resume-checkpoints')
    original = PassReportGraph._freeze_source_snapshot
    attempts = []
    def freeze(graph, state):
        attempts.append(state['run_id'])
        if len(attempts) == 1:
            raise OSError('offline failure before source snapshot')
        return original(graph, state)
    monkeypatch.setattr(PassReportGraph, '_freeze_source_snapshot', freeze)
    adapter = R31ReportAdapter(store=reporting.reports, runtime=legacy_pass_runtime(reporting.reports))
    started = []
    with pytest.raises(OSError, match='before source snapshot'):
        adapter.generate(s.job, on_generation_started=lambda *ids: started.append(ids),
            verified_configuration=s.configuration)
    report_id = adapter.resume(s.job, on_generation_started=lambda *ids: started.append(ids),
        verified_configuration=s.configuration)
    assert started[0] == started[1]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert reporting.reports.get_version(report_id)['status'] == 'published'
    snapshot = reporting.reports.load_immutable_snapshot(report_id)
    assert snapshot.posts[0].payload['comments'][0]['content'] == 'old'
