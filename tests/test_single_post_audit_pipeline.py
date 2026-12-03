"""Real task ingestion/claim/result persistence with a deterministic audit provider."""
import json
from pathlib import Path
from uuid import uuid4

import pytest

from backend.audit_agent import pipeline as module
from backend.audit_agent.ingestion import IngestionStore, AuditResultStore
from test_single_post_recovery_pipeline import (
    single_post, freeze_stack, creation_stack, pool_setup, content, A,
)


@pytest.fixture
def audit_task(single_post, monkeypatch):
    import test_unified_draft_configuration as drafts
    import test_single_post_recovery_pipeline as recovery_tests
    old_run, old_command = drafts.run, recovery_tests.command
    monkeypatch.setattr(drafts, 'run', lambda *a, **kw: old_run(*a, client_message_id=uuid4().hex, **kw))
    monkeypatch.setattr(recovery_tests, 'command', lambda *a, **kw: old_command(*a, key=uuid4().hex, **kw))
    s = single_post
    # Production report sources read Job, revision, task membership and audit
    # results from the same database. Preserve that topology for this proof.
    s.ingestion = IngestionStore(s.execution.job_store.db_path)
    results = AuditResultStore(s.ingestion.db_path)
    s.execution.ingestion_store, s.execution.audit_result_store = s.ingestion, results
    factory = s.execution.pipeline_factory
    def make(job_id):
        pipeline = factory(job_id=job_id)
        pipeline.ingestion, pipeline.audit_results = s.ingestion, results
        return pipeline
    s.execution.pipeline_factory = make
    return s


def shared_row(store):
    with store._connect() as db:
        row = db.execute('SELECT * FROM contents').fetchone()
        return dict(row) if row else None


def seed_shared(s, tmp_path):
    batch = tmp_path / 'old-batch.json'
    batch.write_text(json.dumps(dict(task_id='ordinary', platform='dy', keyword='old',
        items=[dict(aweme_id=A.rsplit('/', 1)[-1], desc='old shared post')],
        comments=[dict(aweme_id=A.rsplit('/', 1)[-1], comment_id='old', content='old shared comment')])))
    old = IngestionStore(s.ingestion.db_path)
    old.ingest_batch(batch, tmp_path / 'old-raw')
    old.mark_content_status('dy', A.rsplit('/', 1)[-1], 'completed', 'old-result', task_id='ordinary')
    return shared_row(old)


def provider(s, monkeypatch):
    capture = {'label': 'first', 'calls': [], 'fail': False}
    factory = s.execution.pipeline_factory
    def make(job_id):
        pipeline = factory(job_id=job_id)
        original = pipeline.crawler.run_detail
        def detail(*args, **kwargs):
            output = original(*args, **kwargs)
            output.contents[0]['desc'] = capture['label']
            output.contents[0]['liked_count'] = 10 if capture['label'] == 'first' else 20
            output.comments[0].update(content=capture['label'], comment_id=capture['label'])
            return output
        pipeline.crawler.run_detail = detail
        return pipeline
    s.execution.pipeline_factory = make
    def audit(pipeline, subject):
        capture['calls'].append((pipeline.job_id, subject.desc, [c['content'] for c in subject.comments]))
        if capture['fail']:
            raise RuntimeError('offline provider failure')
        return dict(note_id=subject.note_id, url=subject.url, title=subject.desc, desc=subject.desc,
            summary=subject.comments[0]['content'], decision='pass', risk_level='none',
            categories=[], evidence=[], comments=subject.comments, comments_count=len(subject.comments))
    # Keep _analyze_subject's real capacity/media-readiness checks; substitute only
    # the provider-dependent analysis stage, not claim/ingestion/result storage.
    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject_with_capacity', audit)
    return capture


@pytest.mark.parametrize('old_shared', [False, True])
def test_independent_tasks_audit_own_evidence_without_mutating_shared(audit_task, monkeypatch, tmp_path, old_shared):
    s = audit_task
    original = seed_shared(s, tmp_path) if old_shared else None
    capture = provider(s, monkeypatch)
    s.confirm()
    s.execution.job_store.update_control(s.job, analysis_paused=False)
    first = s.invoke()
    assert first['analysis_status'] == 'completed', first.get('error')
    [ref] = s.ingestion.validated_refs_for_task(s.job)
    assert ref['analyze_status'] == 'completed'
    first_job, first_raw = s.job, Path(ref['raw_item_path'])
    first_bytes = first_raw.read_bytes()
    [first_result] = s.pipelines[-1].audit_results.list_results(job_id=first_job)['items']
    first_result_bytes = Path(first_result['result_path']).read_bytes()
    from backend.reporting.integration_source import CanonicalReportSource, build_immutable_snapshot
    def snapshot():
        source = CanonicalReportSource(s.ingestion.db_path, tmp_path, task_id=s.job,
            verified_execution=s.execution.verify_run_job(s.run))
        return build_immutable_snapshot(source, s.job)
    first_snapshot = snapshot()
    assert first_snapshot.posts[0].payload['comments'][0]['content'] == 'first'
    shared = shared_row(s.ingestion)
    if original:
        assert shared == original
    else:
        assert shared['collection_status'] != 'complete'
        assert not shared['raw_item_path'] and not shared['result_path']
        assert shared['analyze_status'] != 'completed'
    s.store.mark_audit_completed(s.run.id, s.run.claim_token)
    s.store.admission.settle(s.run.id, stopped=True, reason='offline audit fixture completed')
    capture['label'] = 'second'
    s.confirm()
    assert s.job != first_job
    s.execution.job_store.update_control(s.job, analysis_paused=False)
    second = s.invoke()
    assert second['analysis_status'] == 'completed', second.get('error')
    second_snapshot = snapshot()
    assert second_snapshot.posts[0].payload['comments'][0]['content'] == 'second'
    assert second_snapshot.posts[0].payload['investigation_evidence']['interactions']['like_count'] == 20
    assert first_snapshot.posts[0].payload['comments'][0]['content'] == 'first'
    assert len(s.calls) == 2
    assert capture['calls'] == [(first_job, 'first', ['first']), (s.job, 'second', ['second'])]
    [new_result] = s.pipelines[-1].audit_results.list_results(job_id=s.job)['items']
    assert first_result['summary'] == 'first' and new_result['summary'] == 'second'
    assert first_result['id'] != new_result['id']
    assert first_raw.read_bytes() == first_bytes
    assert Path(first_result['result_path']).read_bytes() == first_result_bytes
    assert shared_row(s.ingestion) == shared


def test_resume_missing_task_payload_never_audits_historical_comments(audit_task, monkeypatch, tmp_path):
    s = audit_task.confirm()
    original = seed_shared(s, tmp_path)
    capture = provider(s, monkeypatch)
    s.invoke()
    [ref] = s.ingestion.validated_refs_for_task(s.job)
    Path(ref['raw_item_path']).unlink()
    s.configuration['_resume_action'] = 'resume_analysis'
    s.execution.job_store.update_control(s.job, analysis_paused=False)
    result = s.invoke()
    assert result['status'] == 'failed'
    assert 'selected_content_payload_unavailable' in result['error']
    assert capture['calls'] == []
    assert len(s.calls) == 1
    assert shared_row(s.ingestion) == original


def test_failed_audit_only_changes_this_task(audit_task, monkeypatch, tmp_path):
    s = audit_task.confirm()
    original = seed_shared(s, tmp_path)
    capture = provider(s, monkeypatch)
    capture['fail'] = True
    s.execution.job_store.update_control(s.job, analysis_paused=False)
    result = s.invoke()
    assert result['analysis_status'] != 'completed'
    assert s.ingestion.stats_for_task(s.job)['failed_analysis_count'] == 1
    assert not s.pipelines[-1].audit_results.list_results(job_id=s.job)['items']
    assert shared_row(s.ingestion) == original


def test_report_resume_dispatch_preserves_verified_task_source_and_collection_budget(audit_task, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from backend.task_admission.legacy import enqueue_resume, dispatch_one
    from backend.reporting.integration_source import CanonicalReportSource, build_immutable_snapshot
    from test_unified_draft_configuration import P
    s = audit_task.confirm()
    capture = provider(s, monkeypatch)
    s.execution.job_store.update_control(s.job, analysis_paused=False)
    assert s.invoke()['analysis_status'] == 'completed'
    before = s.snapshot()
    s.store.mark_report_generating(s.run.id, s.run.claim_token)
    s.store.admission.hold(s.run.id, 'report provider unavailable')
    enqueue_resume(s.store.admission, s.execution.job_store.get(s.job), owner=P.id,
        action='resume_report', key='resume-scoped-report')
    completed = []
    def resume(job_id, *, on_generation_started, verified_configuration):
        source = CanonicalReportSource(s.ingestion.db_path, tmp_path, task_id=job_id,
            verified_execution=verified_configuration)
        snapshot = build_immutable_snapshot(source, job_id)
        assert snapshot.posts[0].payload['comments'][0]['content'] == 'first'
        on_generation_started('resumed-generation', 'resumed-version')
        return 'resumed-version'
    worker = SimpleNamespace(store=s.store, execution_adapter=s.execution,
        report_adapter=SimpleNamespace(resume=resume, find_published=lambda *a: None),
        _complete_published_report=lambda run, version: completed.append((run.id, version)))
    assert dispatch_one(worker, s.run.id)['task_id'] == s.run.id
    assert completed == [(s.run.id, 'resumed-version')]
    s.run = s.store.get_run_for_worker(s.run.id)
    assert s.snapshot() == before
    assert len(s.calls) == len(capture['calls']) == 1
