"""Upload tasks reuse real ingestion, claims, failures and result persistence."""
import hashlib
import json
import os
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from backend.audit_agent import pipeline as module
from backend.audit_agent.ingestion import IngestionStore, AuditResultStore
from backend.audit_agent.job_store import JobStore
from backend.uploaded_media.staging import stage_asset, archived_path, UploadMediaNotReady


@pytest.fixture
def task(tmp_path, monkeypatch):
    monkeypatch.setattr(module.settings, 'outputs_dir', tmp_path / 'outputs')
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    monkeypatch.setattr(module.settings, 'analysis_media_scope', 'image_text')
    jobs = JobStore(tmp_path / 'jobs.db')
    monkeypatch.setattr(module, 'job_store', jobs)
    source = tmp_path / 'sources'
    source.mkdir()
    image = BytesIO()
    Image.new('RGB', (2, 2), 'blue').save(image, format='PNG')
    video_path = tmp_path / 'tiny.mp4'
    subprocess.run([os.environ['FFMPEG_PATH'], '-v', 'error', '-f', 'lavfi', '-i',
                    'color=c=blue:s=16x16:d=0.1', '-c:v', 'mpeg4', str(video_path)], check=True)
    records = {}
    def add(kind='image'):
        data = image.getvalue() if kind == 'image' else video_path.read_bytes()
        asset = dict(id='attachment:' + uuid4().hex, filename='same.' + ('png' if kind == 'image' else 'mp4'),
            media_type=kind, content_type='image/png' if kind == 'image' else 'video/mp4',
            size=len(data), sha256=hashlib.sha256(data).hexdigest())
        path = source / asset['id']
        path.write_bytes(data)
        records[asset['id']] = dict(asset, path=str(path))
        return asset
    def resolve(ids, *, principal, session_id):
        assert principal == 'owner' and session_id == 'session'
        return [records[i] for i in ids]
    store = SimpleNamespace(resolve=resolve)
    calls = []
    config = dict(platform='local', crawl_mode='upload', run_crawler=False, keyword='', creator_url='', creator_id='',
        max_notes=10, max_total_notes=10, max_comments=0, max_concurrency=1, analyze_limit=10,
        analysis_batch_size=5, collect_media=True, rule_snapshot={}, prompt_profile_snapshot={},
        _verified_audit_config_revision_id='', upload_manifest=dict(session_id='session', assets=[]))
    jobs.create(job_id='upload-task', **{k: v for k, v in config.items() if not k.startswith('_')})
    def make():
        p = module.AuditPipeline('upload-task')
        p.ingestion = IngestionStore(jobs.db_path)
        p.audit_results = AuditResultStore(jobs.db_path)
        p._m3_snapshot_validator = lambda: config
        p._upload_asset_store, p._upload_owner = store, 'owner'
        return p
    def audit(p, subject):
        calls.append(subject.note_id)
        assert len(subject.local_image_paths + subject.local_video_paths) == 1
        assert not subject.image_urls and not subject.video_urls
        assert subject.author == {}
        return dict(note_id=subject.note_id, title=subject.title, platform='local', summary='checked',
                    risk_level='none', decision='pass', evidence=[], comments=[], categories=[])
    monkeypatch.setattr(module.AuditPipeline, '_analyze_subject_with_capacity', audit)
    return SimpleNamespace(add=add, config=config, make=make, jobs=jobs, calls=calls, records=records,
                           store=store, root=tmp_path / 'outputs' / 'upload-task')


def execute(t):
    p = t.make()
    p.run(SimpleNamespace(**t.config))
    return p


def test_all_31_mixed_assets_ignore_platform_count_and_image_scope(task):
    t = task
    t.config['upload_manifest']['assets'] = [t.add('video' if i % 2 else 'image') for i in range(31)]
    p = execute(t)
    job = t.jobs.get(p.job_id)
    assert job['analysis_status'] == 'completed', job.get('error')
    assert t.calls == [a['id'] for a in t.config['upload_manifest']['assets']]
    refs = p.ingestion.validated_refs_for_task(p.job_id)
    assert len(refs) == 31 and all(r['analyze_status'] == 'completed' for r in refs)
    assert sorted(r['item']['upload_order'] for r in refs) == list(range(31))
    assert len(p.audit_results.list_results(job_id=p.job_id, limit=100)['items']) == 31
    execute(t)
    assert len(t.calls) == 31


def test_corrupt_source_failed_coverage_and_restart_preserves_success(task):
    t = task
    good, bad = t.add(), t.add('video')
    t.config['upload_manifest']['assets'] = [good, bad]
    source = Path(t.records[bad['id']]['path'])
    original = source.read_bytes()
    source.write_bytes(b'x' * len(original))
    p = execute(t)
    refs = {r['content_key']: r for r in p.ingestion.validated_refs_for_task(p.job_id)}
    assert refs[good['id']]['analyze_status'] == 'completed'
    assert refs[bad['id']]['analyze_status'] == 'failed'
    assert t.calls == [good['id']]
    failure = json.loads(next((t.root / 'post_failures').glob('*.json')).read_text())
    assert failure['upload_attachment'] == bad and failure['upload_order'] == 1
    assert failure['error_code'] == 'upload_media_not_ready'
    source.write_bytes(original)
    p = t.make()
    p.resume_pending_analysis()
    assert t.calls == [good['id'], bad['id']]
    assert t.jobs.get(p.job_id)['analysis_status'] == 'completed'


def test_archive_survives_source_deletion_and_rechecks_consumption(task):
    t = task
    asset = t.add()
    t.config['upload_manifest']['assets'] = [asset]
    p = t.make()
    p._configure_upload_source(t.config, 'upload')
    p._ready_upload_asset(asset["id"])
    Path(t.records[asset['id']]['path']).unlink()
    assert p._ready_upload_asset(asset['id'])[0].is_file()
    path = archived_path(t.root, asset)
    path.write_bytes(b'x' * asset['size'])
    execute(t)
    assert t.calls == []
    assert t.jobs.get(p.job_id)['analysis_status'] == 'partial'


def test_staging_cancellation_cleans_temporary_and_can_retry(task):
    t = task
    asset = t.add()
    with pytest.raises(UploadMediaNotReady, match='暂停'):
        stage_asset(t.root, asset, store=t.store, owner='owner', session_id='session', stop=lambda: True)
    assert not list(t.root.rglob('.stage-*'))
    assert not archived_path(t.root, asset).exists()
    assert stage_asset(t.root, asset, store=t.store, owner='owner', session_id='session').is_file()


def test_unverified_upload_never_consumes_source(task):
    t = task
    t.config['upload_manifest']['assets'] = [t.add()]
    p = t.make()
    p._m3_snapshot_validator = lambda: None
    p.run(SimpleNamespace(**t.config))
    assert t.jobs.get(p.job_id)['status'] == 'failed'
    assert t.calls == [] and not list(t.root.rglob('*.png'))


def test_paused_upload_ingests_full_manifest_then_restart_stages_pending(task):
    t = task
    t.config['upload_manifest']['assets'] = [t.add(), t.add('video')]
    t.jobs.update_control('upload-task', analysis_paused=True)
    p = execute(t)
    assert t.jobs.get(p.job_id)['analysis_status'] == 'paused'
    assert len(p.ingestion.validated_refs_for_task(p.job_id)) == 2
    assert not t.calls and not list(t.root.rglob('.stage-*'))
    t.make().resume_pending_analysis()
    assert len(t.calls) == 2
    assert t.jobs.get(p.job_id)['analysis_status'] == 'completed'


def test_missing_and_unsafe_archive_are_failed_individually(task, tmp_path):
    t = task
    good, missing, unsafe = t.add(), t.add(), t.add()
    t.config['upload_manifest']['assets'] = [good, missing, unsafe]
    Path(t.records[missing['id']]['path']).unlink()
    outside = tmp_path / 'outside'
    outside.mkdir()
    link = t.root / 'assets' / unsafe['id']
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    p = execute(t)
    assert t.calls == [good['id']]
    refs = p.ingestion.validated_refs_for_task(p.job_id)
    assert sum(r['analyze_status'] == 'failed' for r in refs) == 2
    assert not list(outside.iterdir())


@pytest.mark.parametrize('tamper', ['foreign_task', 'title', 'desc', 'missing_member', 'order', 'comments', 'author'])
def test_resume_rejects_tampered_pending_inputs_before_model(task, tamper):
    t = task
    t.config['upload_manifest']['assets'] = [t.add(), t.add('video')]
    t.jobs.update_control('upload-task', analysis_paused=True)
    p = execute(t)
    refs = p.ingestion.validated_refs_for_task(p.job_id)
    assert len(refs) == 2 and not t.calls
    if tamper == 'missing_member':
        with p.ingestion._connect() as db:
            db.execute('DELETE FROM task_contents WHERE task_id=? AND content_id=?',
                       (p.job_id, refs[0]['content_id']))
            db.commit()
    else:
        path = Path(refs[0]['raw_item_path'])
        payload = json.loads(path.read_text())
        if tamper == 'foreign_task':
            payload['task_id'] = 'other-job'
        elif tamper == 'comments':
            payload['comments'] = [{'content': 'unconfirmed'}]
        elif tamper == 'order':
            payload['item']['upload_order'] = 99
        else:
            payload['item'][tamper] = 'unconfirmed'
        path.write_text(json.dumps(payload))
    t.make().resume_pending_analysis()
    assert not t.calls
    assert t.jobs.get(p.job_id)['analysis_status'] == 'failed'


def test_restart_before_ingestion_reuses_partial_archive_and_initializes_all_members(task):
    t = task
    first, second = t.add(), t.add('video')
    t.config['upload_manifest']['assets'] = [first, second]
    stage_asset(t.root, first, store=t.store, owner='owner', session_id='session')
    Path(t.records[first['id']]['path']).unlink()
    p = t.make()
    p.resume_pending_analysis()
    assert t.calls == [first['id'], second['id']]
    assert t.jobs.get(p.job_id)['analysis_status'] == 'completed'
    t.make().resume_pending_analysis()
    assert t.calls == [first['id'], second['id']]
