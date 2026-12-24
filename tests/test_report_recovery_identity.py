"""Existing Worker and admission guards must reject task-level fallback aliases."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.audit_agent.config import settings
from backend.investigation_creation.adapters import R31ReportAdapter
from backend.investigation_creation.contracts import RunStatus
from backend.reporting.runtime import R31ReportRuntime
from backend.task_admission.recovery import finalize_published
from test_pass_report import seed_audit
from test_task_admission import stack, make_run, worker_for, FakeExecutionAdapter


@pytest.fixture
def identity(stack, tmp_path, monkeypatch, request):
    creation, _, (owner, _) = stack
    source, reports = seed_audit(tmp_path)
    # Prepare a historical published sibling through the real deterministic graph.
    # Required-auth mode is restored before any Worker/recovery operation.
    sibling = None
    if getattr(request, 'param', True):
        with monkeypatch.context() as setup:
            setup.setattr(settings, 'app_auth_mode', 'local')
            sibling = R31ReportRuntime(reports).generate('new-search-task', source=source,
                checkpoint_path=tmp_path / 'historical-report_checkpoints.sqlite3')
    original = reports.create_generation('new-search-task', model='deterministic', prompt_version='test')
    other = reports.create_generation('another-job', model='deterministic', prompt_version='test')
    run = make_run(creation, owner, 'identity', platform='dy')
    claimed = creation.claim_next('identity-worker', lease_timeout_seconds=60)
    assert claimed.id == run.id
    claimed = creation.bind_job(run.id, claimed.claim_token, 'new-search-task')
    claimed = creation.mark_pipeline_started(run.id, claimed.claim_token)
    claimed = creation.mark_pipeline_returned(run.id, claimed.claim_token)
    claimed = creation.mark_report_generating(run.id, claimed.claim_token)
    binding = creation.get_report_binding(run.id)
    creation.bind_report_generation_started(run.id, generation_key=binding.generation_key,
        r31_run_id=original['run_id'], report_version_id=original['report_version_id'])
    execution = FakeExecutionAdapter()
    execution.jobs['new-search-task'] = execution.completed_state()
    runtime = R31ReportRuntime(reports)
    generation = Mock(side_effect=AssertionError('automatic generation must remain fenced'))
    resume = Mock(side_effect=AssertionError('automatic resume must remain fenced'))
    monkeypatch.setattr(runtime, 'generate', generation)
    monkeypatch.setattr(runtime, 'resume', resume)
    adapter = R31ReportAdapter(store=reports, runtime=runtime)
    worker = worker_for(creation, execution, adapter)
    return SimpleNamespace(creation=creation, run=claimed, reports=reports, sibling=sibling,
        original=original, other=other, adapter=adapter, worker=worker, execution=execution,
        generation=generation, resume=resume)


@pytest.mark.parametrize('identity_kind', ['empty', 'nonexistent', 'sibling', 'other_task', 'missing_binding'])
def test_worker_never_accepts_wrong_published_version(identity, identity_kind):
    p = identity
    ids = {'empty': '', 'nonexistent': 'report-run:missing',
        'sibling': p.sibling.run_id, 'other_task': p.other['run_id']}
    with p.creation._connect() as db:
        if identity_kind == 'missing_binding':
            db.execute('DELETE FROM investigation_report_generation_bindings WHERE run_id=?', (p.run.id,))
        else:
            db.execute('UPDATE investigation_report_generation_bindings SET r31_run_id=? WHERE run_id=?',
                (ids[identity_kind], p.run.id))
    # Empty identity really does use task fallback; downstream version guard is essential.
    if identity_kind == 'empty':
        assert p.adapter.find_published('new-search-task', r31_run_id='') == p.sibling.report_version_id
    with p.reports._connect() as db:
        counts_before = tuple(db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
            for table in ('report_generation_runs', 'report_model_steps', 'report_versions'))
    published_before = p.reports.list_published_versions_for_task('new-search-task')
    outcome = p.worker._recover_report_exception(p.run, RuntimeError('checkpoint failed'))
    assert outcome.status != RunStatus.PUBLISHED
    binding = p.creation.get_report_binding(p.run.id)
    if binding:
        assert binding.report_version_id == p.original['report_version_id']
        assert binding.state == 'STARTED'
    assert p.worker.session_adapter.calls == 0
    with pytest.raises(ValueError, match='does not match the Run binding'):
        p.worker.run_once()
    assert p.creation.get_run_for_worker(p.run.id).status != RunStatus.PUBLISHED
    assert p.creation.admission.for_task(p.run.id)['state'] != 'SUCCEEDED'
    p.generation.assert_not_called()
    p.resume.assert_not_called()
    assert p.execution.pipeline_calls == p.worker.session_adapter.calls == 0
    with p.reports._connect() as db:
        assert tuple(db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
            for table in ('report_generation_runs', 'report_model_steps', 'report_versions')) == counts_before
    assert p.reports.list_published_versions_for_task('new-search-task') == published_before
    assert p.creation.get_report_binding(p.run.id) == binding


@pytest.mark.parametrize('candidate', ['sibling', 'other_task'])
def test_admission_finalization_preserves_original_version_binding(identity, candidate):
    p = identity
    version = p.sibling.report_version_id if candidate == 'sibling' else p.other['report_version_id']
    row = p.creation.admission.for_task(p.run.id)
    with pytest.raises(ValueError, match='does not match'):
        finalize_published(p.worker, row, version)
    binding = p.creation.get_report_binding(p.run.id)
    assert binding.report_version_id == p.original['report_version_id']
    assert p.creation.admission.for_task(p.run.id)['state'] == 'RESERVED'
    assert p.worker.session_adapter.calls == 0


@pytest.mark.parametrize('identity', [False], indirect=True)
def test_started_unpublished_generation_stops_without_automatic_replay(identity):
    p = identity
    assert p.adapter.find_published('new-search-task', r31_run_id=p.original['run_id']) is None
    outcome = p.worker._recover_report_exception(p.run, RuntimeError('checkpoint uncertain'))
    assert outcome.status == RunStatus.INTERRUPTED
    assert outcome.error_code == 'report_generation_result_unknown'
    p.worker.run_once()
    p.generation.assert_not_called()
    p.resume.assert_not_called()
    assert p.execution.pipeline_calls == p.worker.session_adapter.calls == 0
    assert p.creation.get_report_binding(p.run.id).report_version_id == p.original['report_version_id']
