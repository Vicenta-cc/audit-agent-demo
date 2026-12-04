"""Real frozen Run -> Job -> persisted ingestion/results -> Worker completion."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from backend.audit_agent.audit_policy_store import TaskAuditConfigRevisionStore
from backend.audit_agent.ingestion import IngestionStore, AuditResultStore
from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
from backend.investigation_creation.contracts import ConfirmAndQueueCommand
from backend.investigation_creation.errors import AuthoritativeAuditProviderUnavailableError
from backend.investigation_creation.worker import InvestigationWorker
from test_investigation_creation_conversation import creation_stack
from test_upload_draft_binding import source, P


def prepared(stack, count=31, validator=None, pipeline_factory=None, uploads=None):
    app, session, assets, command = source(stack, count=count, uploads=uploads)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    queued = app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id, expected_revision=1,
        confirmed=True, idempotency_key='worker'), principal=P)
    ingestion = IngestionStore(stack['jobs'].db_path)
    results = AuditResultStore(stack['jobs'].db_path)
    kwargs = {'pipeline_factory': pipeline_factory} if pipeline_factory else {}
    adapter = AuditPipelineExecutionAdapter(job_store=stack['jobs'], ingestion_store=ingestion,
        audit_result_store=results, revision_store=TaskAuditConfigRevisionStore(stack['jobs'].db_path),
        crawler_account_store=app.resource_service.crawler_account_store,
        test_provider_validator=validator or (lambda configuration: None), **kwargs)
    worker = InvestigationWorker(app.store, execution_adapter=adapter, report_adapter=object(), session_adapter=object())
    run = app.store.claim_next('test-upload-worker', task_id=queued.id)
    return app, run, adapter, worker


def ingest_complete(app, run, adapter, tmp_path, *, failed=0):
    job_id = adapter.ensure_job(run)
    run = app.store.bind_job(run.id, run.claim_token, job_id)
    manifest = run.confirmed_configuration['execution']['upload_manifest']
    items = [dict(note_id=a['id'], title=a['filename'], upload_attachment=a, upload_order=i)
             for i, a in enumerate(manifest['assets'])]
    batch = tmp_path / 'batch.json'
    batch.write_text(json.dumps(dict(task_id=job_id, platform='local', items=items, comments=[])))
    refs = adapter.ingestion_store.ingest_batch(batch, tmp_path / 'raw')
    for index, ref in enumerate(refs):
        if index < failed:
            adapter.ingestion_store.mark_content_status('local', ref['content_key'], 'failed', task_id=job_id)
        else:
            result = adapter.audit_result_store.upsert_result(job_id=job_id, platform='local',
                content_key=ref['content_key'], content_id=ref['content_id'],
                result=dict(note_id=ref['content_key'], title=ref['item']['title'], decision='pass', risk_level='none',
                            summary='审核完成', author={}, upload_attachment=ref['item']['upload_attachment']),
                audit_config_revision_id=adapter.job_store.get(job_id)['current_audit_config_revision_id'])
            adapter.ingestion_store.mark_content_status('local', ref['content_key'], 'completed',
                task_id=job_id, audit_result_id=result['id'])
    adapter.job_store.update(job_id, status='completed', analysis_status='completed', crawl_status='skipped')
    return run, manifest


def test_31_persisted_results_pass_actual_adapter_and_worker_without_crawler(creation_stack, tmp_path, monkeypatch):
    app, run, adapter, worker = prepared(creation_stack)
    monkeypatch.setattr(adapter.crawler_account_store, 'available_accounts', lambda *a, **kw: pytest.fail('upload used crawler'))
    run, manifest = ingest_complete(app, run, adapter, tmp_path)
    state = adapter.get_job_state(run.job_id)
    assert len(state['audit_results']) == state['task_stats']['completed_analysis_count'] == 31
    assert worker._completion_gate_failure(run, state=state) is None
    assert adapter.verify_run_job(run)['upload_manifest'] == manifest
    assert adapter.job_store.get(run.job_id)['effective_config']['upload_manifest'] == manifest


@pytest.mark.parametrize('tamper', ['omit', 'order', 'foreign'])
def test_worker_rejects_incomplete_or_swapped_upload_membership(creation_stack, tmp_path, tamper):
    app, run, adapter, worker = prepared(creation_stack, count=2)
    run, manifest = ingest_complete(app, run, adapter, tmp_path)
    memberships, refs = adapter.ingestion_store.validated_selection_for_task(run.job_id)
    if tamper == 'omit':
        with adapter.ingestion_store._connect() as db:
            db.execute('DELETE FROM task_contents WHERE id=?', (memberships[0]['task_content_id'],))
    else:
        path = __import__('pathlib').Path(refs[0]['raw_item_path'])
        payload = json.loads(path.read_text())
        if tamper == 'order':
            payload['item']['upload_order'] = 1
        else:
            payload['item']['upload_attachment']['id'] = 'attachment:' + 'f' * 32
        path.write_text(json.dumps(payload))
    assert worker._completion_gate_failure(run) is not None


def test_partial_failure_keeps_all_frozen_memberships(creation_stack, tmp_path):
    app, run, adapter, worker = prepared(creation_stack, count=3)
    run, _ = ingest_complete(app, run, adapter, tmp_path, failed=1)
    assert worker._completion_gate_failure(run, allow_failed_posts=True) is None
    assert worker._completion_gate_failure(run, allow_failed_posts=False) is not None


def test_uploaded_job_still_requires_provider_availability(creation_stack):
    def unavailable(configuration):
        raise RuntimeError('provider unavailable')
    app, run, adapter, _ = prepared(creation_stack, count=1, validator=unavailable)
    with pytest.raises(AuthoritativeAuditProviderUnavailableError):
        adapter.ensure_job(run)
    assert adapter.job_store.get(adapter.job_id_for_run(run.id)) is None


def test_adapter_injects_private_source_from_run_not_request(creation_stack, tmp_path):
    captured = []
    class Pipeline:
        def __init__(self, **kw):
            pass
        def run(self, request):
            captured.append((self._upload_asset_store, self._upload_owner, self._m3_snapshot_validator()))
    app, run, adapter, _ = prepared(creation_stack, count=1, pipeline_factory=Pipeline)
    run, manifest = ingest_complete(app, run, adapter, tmp_path)
    configuration = adapter.verify_run_job(run) | {'_authoritative_m3_contract': True}
    adapter.run_pipeline(run.job_id, configuration)
    store, owner, actual = captured[0]
    assert store.root == app.attachments.root and owner == P.id
    assert actual['upload_manifest'] == manifest
