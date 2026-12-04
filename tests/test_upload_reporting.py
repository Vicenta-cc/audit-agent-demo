"""Frozen upload Run -> canonical report snapshot and existing publication."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.reporting.integration_source import CanonicalReportSource, build_immutable_snapshot
from backend.reporting.runtime import R31ReportRuntime
from backend.reporting.store import ReportStore
from test_investigation_creation_conversation import creation_stack
from test_upload_worker_contract import prepared, ingest_complete


@pytest.fixture
def upload_reporting(creation_stack, tmp_path):
    def make(count=3, failed=1, uploads=None):
        app, run, adapter, worker = prepared(creation_stack, count=count, uploads=uploads)
        run, manifest = ingest_complete(app, run, adapter, tmp_path, failed=failed)
        reports = ReportStore(adapter.job_store.db_path)
        verified = adapter.verify_run_job(run)
        source = CanonicalReportSource(reports.db_path, tmp_path / 'outputs', task_id=run.job_id, verified_execution=verified)
        return SimpleNamespace(app=app, run=run, job=run.job_id, adapter=adapter, worker=worker,
            manifest=manifest, reports=reports, source=source, root=tmp_path,
            publish=lambda: R31ReportRuntime(reports).generate(run.job_id, source=source, model_client=None,
                checkpoint_path=tmp_path / 'checkpoint.sqlite3'))
    return make


def test_upload_snapshot_freezes_failed_names_order_and_media_contents(upload_reporting):
    s = upload_reporting()
    snapshot = build_immutable_snapshot(s.source, s.job)
    assert len(snapshot.posts) == 2
    assert snapshot.statistics['source_task_identity']['upload_manifest'] == s.manifest
    coverage = snapshot.statistics['source_coverage']
    assert [m['attachment_id'] for m in coverage['uploaded_materials']] == [a['id'] for a in s.manifest['assets']]
    assert [m['order'] for m in coverage['uploaded_materials']] == [0, 1, 2]
    assert [m['status'] for m in coverage['uploaded_materials']] == ['failed', 'completed', 'completed']
    assert coverage['excluded_failed_posts'][0]['filename'] == s.manifest['assets'][0]['filename']
    assert snapshot.posts[0].payload['upload_attachment'] == s.manifest['assets'][1]
    assert snapshot.posts[0].payload['upload_order'] == 1


def test_upload_report_requires_verified_frozen_run(upload_reporting):
    s = upload_reporting()
    unverified = CanonicalReportSource(s.reports.db_path, s.root)
    with pytest.raises(ValueError, match='verified frozen Run'):
        build_immutable_snapshot(unverified, s.job)


@pytest.mark.parametrize('damage', ['raw_task', 'metadata', 'missing_failed_member', 'result_revision'])
def test_upload_report_refuses_inconsistent_source(upload_reporting, damage):
    s = upload_reporting()
    members, refs = s.adapter.ingestion_store.validated_selection_for_task(s.job)
    if damage in {'raw_task', 'metadata'}:
        path = Path(refs[0]['raw_item_path'])
        payload = json.loads(path.read_text())
        if damage == 'raw_task':
            payload['task_id'] = 'another-job'
        else:
            payload['item']['upload_attachment']['filename'] = 'swapped.png'
        path.write_text(json.dumps(payload))
    else:
        with s.adapter.ingestion_store._connect() as db:
            if damage == 'missing_failed_member':
                db.execute('DELETE FROM task_contents WHERE id=?', (members[0]['task_content_id'],))
            else:
                db.execute("UPDATE audit_results SET audit_config_revision_id='different' WHERE job_id=?", (s.job,))
    with pytest.raises(ValueError):
        build_immutable_snapshot(s.source, s.job)


def test_report_adapter_passes_verified_upload_source(upload_reporting, monkeypatch):
    from backend.investigation_creation.adapters import R31ReportAdapter
    s = upload_reporting()
    captured = {}
    def generate(task_id, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(report_version_id='published')
    adapter = R31ReportAdapter(store=s.reports, runtime=SimpleNamespace(generate=generate))
    monkeypatch.setattr(adapter, 'verify_published', lambda *a, **kw: None)
    configuration = s.adapter.verify_run_job(s.run)
    assert adapter.generate(s.job, on_generation_started=lambda *a: None,
        verified_configuration=configuration) == 'published'
    assert captured['source'].upload_configuration(s.job) == configuration
