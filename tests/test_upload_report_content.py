"""Frozen upload content reaches the existing report Q&A without diagnostics."""
import json
from copy import deepcopy

import pytest

from hermes_m0.pass_support import project_pass_content
from hermes_m0.real_report_repository import _project_post_content


def frozen_content():
    from backend.audit_agent.pipeline import AuditPipeline
    pipeline = AuditPipeline.__new__(AuditPipeline)
    ocr_chunks = pipeline._build_ocr_context_chunks(
        [{'frame_id': 'chunk-frame', 'timestamp': 1, 'ocr_text': 'chunk original', 'ocr_text_zh': '分块译文'}], 'seg1')
    asr_chunks = pipeline._build_asr_context_chunks(
        {'segments': [{'start': 0, 'end': 2, 'source_text_dolphin': 'dolphin original',
                       'source_text_mms': 'mms original', 'translation_zh': '分块语音译文'}]}, 0, 3, 'seg1')
    return {
        'caption': 'stored caption',
        'upload_attachment': {'attachment_id': 'image-one', 'filename': 'same.png',
                              'media_type': 'image', 'path': '/private/original.png'},
        'upload_order': 2,
        'source_content': {
            'desc': 'stored caption',
            'image_analyses': [{'ocr_text': '招牌原文', 'ocr_text_zh': '招牌译文',
                'visual_summary': '店铺前有自行车', 'audit_status': 'completed',
                'local_path': '/private/image.png', 'raw_response': 'provider internals'}],
            'video_results': [{
                'local_path': '/private/video.mp4', 'duration': 3,
                'transcript': {'text': 'hello', 'text_zh': '你好', 'language': 'en',
                    'segments': [{'start': 0, 'end': 2, 'text': 'hello',
                                  'translation_zh': '你好', 'raw_response': 'secret'}]},
                'timeline_frames': [{'frame_id': 'f1', 'timestamp': 1,
                    'ocr_text': 'frame lettering', 'visual_summary': 'a cyclist',
                    'asset_rel': 'private/frame.png'}],
                'ocr_track': {'states': [{'state_id': 's1', 'start_ts': 0,
                    'end_ts': 3, 'text': 'street name', 'frame_path': '/private/frame.png'}],
                    'metrics': {'provider': 'internal'}},
                'segment_reviews': [{'segment_id': 'seg1', 'start': 0, 'end': 3,
                    'ocr_chunks': ocr_chunks, 'asr_chunks': asr_chunks,
                    'analysis': {'segment_summary': 'cyclist passes store',
                                 'audit_status': 'completed', 'raw_response': 'secret'},
                    'frames': [{'frame_id': 'f1', 'ocr_text': 'frame lettering',
                                'asset_rel': 'private/frame.png'}]}],
            }],
        },
    }


@pytest.mark.parametrize('project', [project_pass_content, _project_post_content])
def test_content_projection_keeps_ocr_asr_visual_frames_without_private_paths(project):
    payload = frozen_content()
    original = deepcopy(payload)
    content = project(payload)
    assert payload == original
    assert content['upload_attachment'] == dict(attachment_id='image-one', filename='same.png', media_type='image')
    assert content['upload_order'] == 2
    assert content['images'][0]['ocr_text'] == '招牌原文'
    assert content['images'][0]['visual_summary'] == '店铺前有自行车'
    video, = content['videos']
    assert video['speech_transcript']['original_text'] == 'hello'
    assert video['speech_transcript']['translated_text'] == '你好'
    assert video['speech_transcript']['segments'][0]['translation_zh'] == '你好'
    assert video['timeline_frames'][0]['ocr_text'] == 'frame lettering'
    assert video['ocr_track']['states'][0]['text'] == 'street name'
    segment = video['segment_reviews'][0]
    assert segment['analysis']['segment_summary'] == 'cyclist passes store'
    assert segment['ocr_chunks'] == original['source_content']['video_results'][0]['segment_reviews'][0]['ocr_chunks']
    assert segment['asr_chunks'] == original['source_content']['video_results'][0]['segment_reviews'][0]['asr_chunks']
    encoded = json.dumps(content)
    for private in ('/private/', 'private/frame.png', 'raw_response', 'provider', 'secret', 'metrics'):
        assert private not in encoded
    assert 'evidence_items' not in content


def test_existing_caption_and_transcript_contracts_stay_intact():
    payload = frozen_content()
    safe, risk = project_pass_content(payload), _project_post_content(payload)
    assert safe['author_caption'] == risk['author_caption'] == 'stored caption'
    assert safe['videos'][0]['speech_transcript']['text'] == 'hello'
    assert risk['videos'][0]['speech_transcript']['text'] == '你好'

from backend.reporting.sqlite_snapshot import sqlite_snapshot
from hermes_m0.runtime import configure_real_report_runtime
from hermes_m0.real_report_repository import PublishedReportLoadError
from test_investigation_creation_conversation import creation_stack
from test_upload_reporting import upload_reporting


def update_result(s, *, risk=False, media=None):
    row = s.adapter.audit_result_store.list_results(job_id=s.job)['items'][0]
    result = dict(row)
    result.update(media or frozen_content()['source_content'])
    result.update(decision='review' if risk else 'pass', risk_level='medium' if risk else 'none')
    return s.adapter.audit_result_store.upsert_result(job_id=s.job, platform='local',
        content_key=row['content_key'], content_id=row['content_id'], result=result,
        audit_config_revision_id=s.adapter.job_store.get(s.job)['current_audit_config_revision_id'])


def tool_service(s, receipt, database, database_hash):
    version = s.reports.get_version(receipt.report_version_id)
    snapshot = s.reports.get_source_snapshot(receipt.report_version_id)
    return configure_real_report_runtime(database, report_version_id=receipt.report_version_id,
        expected_database_sha256=database_hash, expected_content_hash=version['content_hash'],
        expected_snapshot_hash=snapshot['snapshot_hash'], ledger_path=s.root / 'tool-ledger.sqlite3')


@pytest.mark.parametrize('risk', [False, True])
def test_existing_tools_read_frozen_upload_content_and_failed_same_name(upload_reporting, risk):
    s = upload_reporting(count=2, failed=1)
    update_result(s, risk=risk)
    receipt = s.publish()
    # Later mutable results cannot change the published content.
    update_result(s, media={'image_analyses': [], 'video_results': []})
    with sqlite_snapshot(s.reports.db_path) as (database, database_hash):
        service = tool_service(s, receipt, database, database_hash)
        service.bind_session('upload-content')
        overview = json.loads(service.dispatch('read_report', {}, session_id='upload-content', turn_id='one'))
        assert overview['ok'], overview
        encoded = json.dumps(overview, ensure_ascii=False)
        for asset in s.manifest['assets']:
            assert asset['id'] in encoded
            assert asset['filename'] in encoded
        assert 'failed' in encoded
        coverage = s.reports.load_immutable_snapshot(receipt.report_version_id).statistics['source_coverage']
        assert coverage['uploaded_materials'][0]['reason'] in encoded
        assert overview['data']['statistics']['accounts_applicability'] == 'not_applicable'
        assert overview['data']['statistics']['comment_audit_coverage']['applicability'] == 'not_applicable'
        assert overview['data']['statistics']['comment_audit_coverage']['available'] is False
        assert overview['data']['statistics']['comment_audit_coverage']['total'] is None
        assert len(overview['data']['post_previews']) == 1
        assert overview['data']['post_previews'][0]['author'] == '不适用（上传素材）'
        assert overview['data']['post_previews'][0]['comment_count'] is None
        post_ref = overview['data']['post_previews'][0]['ref']
        response = json.loads(service.dispatch('read_posts', {'post_refs': [post_ref]},
            session_id='upload-content', turn_id='two'))
        assert response['ok'], response
        encoded = json.dumps(response, ensure_ascii=False)
        for text in ('招牌原文', '店铺前有自行车', 'hello', '你好', 'frame lettering', 'street name', 'cyclist passes store',
                     'chunk original', 'dolphin original', 'mms original', 'seg1/ocr:1', 'seg1/asr:1', 'asr_raw:1', 'chunk-frame'):
            assert text in encoded
        assert '/private/' not in encoded and 'provider internals' not in encoded
        assert s.manifest['assets'][1]['id'] in encoded
        assert s.manifest['assets'][0]['id'] not in encoded
        comments = json.loads(service.dispatch('list_post_comments', {'post_ref': post_ref, 'limit': 20},
            session_id='upload-content', turn_id='three'))
        assert comments['ok'], comments
        assert comments['content_state'] == 'not_applicable'
        assert comments['data']['total_count'] is None
        statistics = json.loads(service.dispatch('get_report_account_statistics', {},
            session_id='upload-content', turn_id='four'))
        assert statistics['ok'], statistics
        assert statistics['data']['statistics']['accounts_applicability'] == 'not_applicable'
        assert statistics['data']['statistics']['unresolved_post_count'] is None
        assert service.account_activity._load_repository().corpus.occurrences == ()



def test_frozen_failed_material_coverage_tamper_is_rejected(upload_reporting):
    s = upload_reporting()
    receipt = s.publish()
    with s.reports._connect() as db:
        row = db.execute('SELECT id, statistics_json FROM report_source_snapshots').fetchone()
        statistics = json.loads(row['statistics_json'])
        statistics['source_coverage']['uploaded_materials'][0]['filename'] = 'tampered.png'
        # Simulate offline corruption beyond the normal immutable-write guard.
        db.execute('DROP TRIGGER report_snapshots_no_update')
        db.execute('UPDATE report_source_snapshots SET statistics_json=? WHERE id=?',
                   (json.dumps(statistics), row['id']))
    with sqlite_snapshot(s.reports.db_path) as (database, database_hash):
        with pytest.raises(PublishedReportLoadError, match='Snapshot hash'):
            tool_service(s, receipt, database, database_hash)


def test_published_real_image_video_survive_deleted_upload_sources(upload_reporting, tmp_path):
    import os
    import subprocess
    from io import BytesIO
    from pathlib import Path
    from PIL import Image
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.reporting import create_reporting_router
    from backend.reporting.store import ReportStore
    from backend.uploaded_media.staging import stage_asset

    image = BytesIO()
    Image.new('RGB', (8, 8), 'blue').save(image, format='PNG')
    video = tmp_path / 'tiny.mp4'
    subprocess.run([os.environ['FFMPEG_PATH'], '-v', 'error', '-f', 'lavfi', '-i',
        'color=c=blue:s=16x16:d=0.1', '-c:v', 'mpeg4', str(video)], check=True)
    uploads = [('same.png', image.getvalue()), ('clip.mp4', video.read_bytes())]
    s = upload_reporting(uploads=uploads, failed=0)
    root = s.root / 'outputs' / s.job
    paths = {}
    for asset in s.manifest['assets']:
        path = stage_asset(root, asset, store=s.app.attachments, owner=s.run.owner_principal,
                           session_id=s.manifest['session_id'])
        paths[asset['id']] = path
    rows = s.adapter.audit_result_store.list_results(job_id=s.job)['items']
    for row in rows:
        asset = next(a for a in s.manifest['assets'] if a['id'] == row['content_key'])
        relative = paths[asset['id']].relative_to(root).as_posix()
        media = {'image_analyses': [{'asset_rel': relative, 'ocr_text': 'archived sign'}]} if asset['media_type'] == 'image' else {
            'video_results': [{'local_path': str(paths[asset['id']]), 'transcript': {'text': 'archived speech'}}]}
        s.adapter.audit_result_store.upsert_result(job_id=s.job, platform='local',
            content_key=row['content_key'], content_id=row['content_id'], result={**row, **media},
            audit_config_revision_id=s.adapter.job_store.get(s.job)['current_audit_config_revision_id'])
    receipt = s.publish()
    for asset in s.manifest['assets']:
        original = s.app.attachments.resolve([asset['id']], principal=s.run.owner_principal,
            session_id=s.manifest['session_id'])[0]
        Path(original['path']).unlink()
    video.unlink()
    reopened = ReportStore(s.reports.db_path)
    snapshot = reopened.load_immutable_snapshot(receipt.report_version_id)
    from backend.reporting.public_references import public_post_and_finding_refs
    public_refs, _ = public_post_and_finding_refs(snapshot)
    app = FastAPI()
    app.include_router(create_reporting_router(reopened, outputs_dir=s.root / 'outputs'))
    with TestClient(app) as client:
        for post in snapshot.posts:
            asset = post.payload['upload_attachment']
            relative = paths[asset['id']].relative_to(root).as_posix()
            url = f'/api/report-versions/{receipt.report_version_id}/posts/{public_refs[post.ref]}/assets'
            expected = dict(uploads)[asset['filename']]
            response = client.get(url, params={'path': relative})
            assert response.status_code == 200, response.text
            assert response.content == expected
            if asset['media_type'] == 'video':
                response = client.get(url, params={'path': relative}, headers={'Range': 'bytes=0-31'})
                assert response.status_code == 206
                assert response.content == expected[:32]
                assert response.headers['content-range'] == f'bytes 0-31/{len(expected)}'
            other_asset = next(a for a in s.manifest['assets'] if a['id'] != asset['id'])
            forbidden = paths[other_asset['id']].relative_to(root).as_posix()
            assert client.get(url, params={'path': forbidden}).status_code == 404
