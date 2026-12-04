"""Backend integration: real media -> Run -> Worker -> report -> existing Q&A.

The media-analysis entry point and provider readiness are stubbed; persistence,
staging and report boundaries use production implementations. HTTP/browser and
actual auditor orchestration are outside this test. No provider/crawler calls.
"""
import json
import os
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from backend.audit_agent import pipeline as module
from backend.hermes_runtime.service import HermesInvestigationAgentService
from backend.investigation_creation.adapters import ProductSessionAdapter, R31ReportAdapter
from backend.reporting.runtime import R31ReportRuntime
from backend.reporting.sqlite_snapshot import sqlite_snapshot
from backend.reporting.store import ReportStore
from backend.reporting.unified_graph import UnifiedAuditReportGraph
from test_investigation_creation_conversation import creation_stack
from test_upload_report_content import tool_service
from test_upload_worker_contract import prepared


@pytest.mark.parametrize('missing_first', [False, True])
def test_real_mixed_batch_reaches_published_report_and_frozen_qa(
    creation_stack, tmp_path, monkeypatch, missing_first,
):
    image = BytesIO()
    Image.new('RGB', (8, 8), 'blue').save(image, format='PNG')
    video = tmp_path / 'tiny.mp4'
    subprocess.run([os.environ['FFMPEG_PATH'], '-v', 'error', '-f', 'lavfi', '-i',
        'color=c=blue:s=16x16:d=0.1', '-c:v', 'mpeg4', str(video)], check=True)
    uploads = [('same.png', image.getvalue()) if index % 2 == 0
               else ('same.mp4', video.read_bytes()) for index in range(31)]
    app, run, adapter, worker = prepared(creation_stack, uploads=uploads)
    manifest = run.confirmed_configuration['execution']['upload_manifest']
    ids = [asset['id'] for asset in manifest['assets']]
    assert len(set(ids)) == 31
    originals = [app.attachments.get_path(asset_id, principal=run.owner_principal,
        session_id=manifest['session_id']) for asset_id in ids]
    if missing_first:
        originals[0].unlink()

    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(module, 'AuditResultStore', lambda: adapter.audit_result_store)
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path / 'outputs')
    monkeypatch.setattr(module.settings, 'data_dir', tmp_path / 'data')
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    monkeypatch.setattr(module.settings, 'analysis_media_scope', 'image_text')
    monkeypatch.setattr(adapter.crawler_account_store, 'available_accounts',
        lambda *a, **kw: pytest.fail('uploads must not acquire crawler accounts'))
    calls = []
    archives = []

    def audit(pipeline, subject):
        calls.append(subject.note_id)
        paths = subject.local_image_paths + subject.local_video_paths
        assert len(paths) == 1 and Path(paths[0]).is_file()
        assert subject.author == {} and not subject.image_urls and not subject.video_urls
        archive = Path(paths[0])
        assert archive.is_relative_to(tmp_path / 'outputs' / pipeline.job_id)
        archives.append(archive)
        media = {'image_analyses': [{'asset_rel': archive.relative_to(
            tmp_path / 'outputs' / pipeline.job_id).as_posix(),
            'ocr_text': 'frozen sign ' + subject.note_id, 'visual_summary': 'blue image'}]} if subject.local_image_paths else {
            'video_results': [{'local_path': str(archive),
                'transcript': {'text': 'frozen speech ' + subject.note_id},
                'timeline_frames': [{'frame_id': 'f1', 'timestamp': 0, 'ocr_text': 'blue frame'}]}]}
        return dict(note_id=subject.note_id, title=subject.title, platform='local', summary='checked',
                    risk_level='none', decision='pass', evidence=[], comments=[], categories=[], **media)

    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject_with_capacity', audit)
    adapter.pipeline_factory = module.AuditPipeline
    reports = ReportStore(adapter.job_store.db_path)
    runtime = R31ReportRuntime(reports, graph_factory=lambda **kw: UnifiedAuditReportGraph(
        **(kw | {'model_client': object(), 'checkpoint_path': tmp_path / 'checkpoint.sqlite3'})))
    worker.report_adapter = R31ReportAdapter(store=reports, runtime=runtime)
    report_service = HermesInvestigationAgentService(report_facade=creation_stack['report_service'].report_facade,
        store=creation_stack['conversation'].store, bind_runtime=False)
    worker.session_adapter = ProductSessionAdapter(report_service)
    try:
        outcome = worker._execute_claimed_run(run)
    finally:
        report_service.close()
    assert outcome.status.value == 'PUBLISHED', (outcome.error_code, outcome.error_message)
    assert outcome.report_version_id and outcome.report_session_id
    expected_ids = ids[1:] if missing_first else ids
    assert calls == expected_ids
    job = adapter.job_store.get(outcome.job_id)
    assert job['crawl_status'] == 'skipped'
    assert len(adapter.audit_result_store.list_results(job_id=outcome.job_id, limit=100)['items']) == len(expected_ids)

    # A fresh reader must use the immutable publication and archived media.
    for original in originals:
        original.unlink(missing_ok=True)
    video.unlink()
    assert all(path.is_file() for path in archives)
    reports = ReportStore(reports.db_path)
    snapshot = reports.load_immutable_snapshot(outcome.report_version_id)
    coverage = snapshot.statistics['source_coverage']['uploaded_materials']
    assert [item['attachment_id'] for item in coverage] == ids
    assert [item['status'] for item in coverage] == (['failed'] if missing_first else []) + ['completed'] * len(expected_ids)
    assert [post.payload['upload_attachment']['id'] for post in snapshot.posts] == expected_ids
    with sqlite_snapshot(reports.db_path) as (database, database_hash):
        service = tool_service(SimpleNamespace(reports=reports, root=tmp_path), outcome, database, database_hash)
        service.bind_session('integrated-upload')
        def call(name, args):
            response = json.loads(service.dispatch(name, args, session_id='integrated-upload', turn_id=name))
            assert response['ok'], response
            return response
        overview = call('read_report', {})
        assert overview['data']['statistics']['accounts_applicability'] == 'not_applicable'
        assert overview['data']['statistics']['comment_audit_coverage']['applicability'] == 'not_applicable'
        if missing_first:
            assert ids[0] in json.dumps(overview) and coverage[0]['reason']
        page = call('list_report_posts', {'page': 3 if missing_first else 4})
        cards = page['data']['post_previews']
        detail = call('read_posts', {'post_refs': [cards[-1]['ref']]})
        encoded = json.dumps(detail)
        assert ids[-1] in encoded and 'frozen sign' in encoded
        assert str(tmp_path) not in encoded
        first_page = call('list_report_posts', {'page': 1})
        video_card = first_page['data']['post_previews'][0 if missing_first else 1]
        video_detail = json.dumps(call('read_posts', {'post_refs': [video_card['ref']]}))
        assert 'frozen speech' in video_detail and 'blue frame' in video_detail
