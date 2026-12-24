"""Offline ordinary pipeline -> adapter spool handoff regression coverage."""
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
import backend.audit_agent.pipeline as module
from backend.audit_agent.auth_state_cipher import AuthStateCipher
from backend.audit_agent.asset_utils import DownloadResult
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.audit_agent.crawler_adapter import MediaCrawlerAdapter
from backend.audit_agent.crawler_child_outputs import ChildOutputSpool
from backend.audit_agent.comment_media_delivery import load_binding, ordinary_binding
from backend.audit_agent.ingestion import AuditResultStore, IngestionStore
from backend.audit_agent.job_store import JobStore
from backend.audit_agent.pipeline import AuditPipeline

CONFIG = dict(download_max_bytes=1024, download_seconds=30, download_attempts=2,
              post_max_resources=100, task_max_resources=600, task_max_bytes=4096)


def _ordinary_pipeline_case(tmp_path, monkeypatch, mode, kind, outcome, *, consumer=False, nonstream=False, nested=False):
    jobs = JobStore(tmp_path/'jobs.sqlite3')
    accounts = CrawlerAccountStore(tmp_path/'accounts.sqlite3')
    ingestion = IngestionStore(tmp_path/'ingestion.sqlite3')
    cipher = AuthStateCipher(Fernet.generate_key())
    account = accounts.create(platform='dy', display_name='fixture')
    accounts.save_auth_state(account['id'], cipher.encrypt({'account': 'fixture'}))
    with accounts._connect() as db:
        db.execute('UPDATE crawler_accounts SET auth_source_generation=profile_generation')
    config = dict(platform='dy', display_name='handoff', crawl_mode=mode, keyword='test',
        keyword_source='keyword', lexicon_category='soft', library_ids=[], capabilities=['text'],
        scoring_template='balanced', rule_snapshot={}, lexicon_keywords=[], creator_url='',
        creator_id='creator', start_page=0, max_notes=1, max_comments=10, max_concurrency=1,
        max_items_per_minute=1, crawler_account_id=account['id'], get_sub_comment=False,
        analyze_limit=0, run_crawler=True, source_output_id=None, analysis_batch_size=1,
        prompt_profile_snapshot={'comment_media_config': CONFIG}, policy_id='', collect_media=True, collect_comments=True)
    if consumer:
        monkeypatch.setattr(module.settings, 'use_remote_vlm', False)
        monkeypatch.setattr(module.settings, 'use_remote_llm', False)
        monkeypatch.setattr(module.settings, 'dashscope_api_key', 'offline-test-key')
        config['rule_snapshot'] = dict(schema_version=2, stage_routes={'comment_audit': ['rule.a'], 'fusion_audit': ['rule.a']})
        config['prompt_profile_snapshot'] = dict(
            libraries=[dict(id='fixture', title='Fixture')], comment_prompt_template='Audit rule.a.',
            comment_media_config={**CONFIG, 'download_max_bytes': 100000, 'task_max_bytes': 1000000,
                'strategy': 'visual_only', 'model': 'fixture-vlm', 'prompt': 'Audit rule.a.', 'rule_ids': ['rule.a'],
                'max_requests': 2, 'max_seconds': 30, 'max_tokens': 3000, 'max_prompt_chars': 12000,
                'transport': dict(mode='direct', base_url=module.settings.dashscope_base_url,
                                  provider_base_url=module.settings.dashscope_base_url),
                'decode_budget': dict(max_bytes=100000, max_pixels=10000, max_total_pixels=100000,
                    max_frames=100, max_seconds=5, max_output_bytes=1000000)})
    if outcome == 'media_disabled':
        config['collect_media'] = False
    if outcome == 'comments_disabled':
        config['collect_comments'] = False
    if outcome == 'config_disabled':
        config['prompt_profile_snapshot'] = {}
    job_id = 'ordinary-handoff'
    jobs.create(job_id=job_id, **config)
    for name, value in [('job_store', jobs), ('crawler_account_store', accounts), ('auth_state_cipher', cipher)]:
        monkeypatch.setattr(module, name, value)
    for name, value in [('outputs_dir', tmp_path/'outputs'), ('auto_analyze_crawled_content', False),
                        ('stream_crawl_analysis', not nonstream), ('batch_ingestion_enabled', True), ('triage_mode', 'off'),
                        ('analysis_media_scope', 'all'), ('crawler_proxy_trial_id', '')]:
        monkeypatch.setattr(module.settings, name, value)
    monkeypatch.delenv('MEDIACRAWLER_PROXY_TRIAL_ID', raising=False)
    pipeline = AuditPipeline.__new__(AuditPipeline)
    pipeline.job_id = job_id
    pipeline.ingestion = ingestion
    pipeline.audit_results = AuditResultStore(tmp_path/'ingestion.sqlite3')
    pipeline.qwen = SimpleNamespace(provider_failure='')
    pipeline.prompt_profile_snapshot = {'comment_media_config': CONFIG}
    pipeline.audit_config_revision_id = ''
    pipeline.rule_snapshot = {}
    pipeline.authoritative_m3 = False
    route = SimpleNamespace()
    downloads = []
    def download(url, target, **kwargs):
        assert kwargs['route_context'] is route
        assert kwargs['required_route'] is True
        downloads.append(url)
        target.write_bytes(assets[url.rsplit('/', 1)[-1]] if consumer else b'attachment')
        return DownloadResult(target)
    monkeypatch.setattr(module, 'download_url_with_error', download)
    item = dict(aweme_id='123', desc='post', aweme_type='68' if kind == 'images' else '0',
                note_download_url='https://example.test/post.jpg' if kind == 'images' else '',
                video_download_url='https://example.test/video.mp4' if kind == 'videos' else '')
    comments = [dict(aweme_id='123', comment_id='c', content='body', pictures=['https://example.test/comment.jpg'])]
    if consumer:
        from io import BytesIO
        from PIL import Image
        png = BytesIO()
        Image.new('RGB', (20, 20), 'red').save(png, format='PNG')
        gif = BytesIO()
        frames = [Image.new('RGB', (20, 20), (i * 20, 10, 50)) for i in range(12)]
        frames[0].save(gif, format='GIF', save_all=True, append_images=frames[1:], duration=100, loop=0)
        assets = {'image.png': png.getvalue(), 'animation.gif': gif.getvalue(), 'broken.png': b'invalid image'}
        comments = [dict(aweme_id='123', comment_id=cid, content=body,
                         pictures=['https://example.test/'+name for name in pictures], **extra)
            for cid, body, pictures, extra in [
                ('c', '', ['image.png'], {}),
                ('image-text', '图片文字', ['image.png'], {}),
                ('gif-text', '动画文字', ['animation.gif'], {}),
                ('child', '子评论文字', ['image.png'], {'parent_comment_id': 'image-text'}),
                ('partial', '保留文本风险', ['image.png', 'broken.png'], {}),
            ]]
    if outcome == 'no_comments':
        comments[0]['pictures'] = []
    if outcome == 'no_media':
        item['note_download_url'] = item['video_download_url'] = ''
    if outcome == 'image_text':
        monkeypatch.setattr(module.settings, 'analysis_media_scope', 'image_text')
    observed = {}
    class Crawler:
        def run_command(self, **kwargs):
            root = kwargs['save_root'].resolve()
            root.mkdir(parents=True, exist_ok=True)
            (root / "mediacrawler_stdout.log").touch()
            state = tmp_path/'spool-state'
            state.mkdir(mode=0o700)
            (state/'outputs').mkdir(mode=0o700)
            spool = ChildOutputSpool.create(state, os.geteuid(), os.getegid(), root, 100000, 50)
            def write(relative, value):
                path = spool.child_root/relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            write('douyin/jsonl/search_contents_1.jsonl', (json.dumps(item)+'\n').encode())
            write('douyin/jsonl/search_comments_1.jsonl', (''.join(json.dumps(c)+'\n' for c in comments)).encode())
            receipt_name = 'media-'+hashlib.sha256(b'123').hexdigest()+'.json'
            receipt = dict(platform='dy', content_id='123', stage='media', status='failed' if outcome == 'failed' else 'complete')
            if outcome not in {'stale', 'no_comments', 'no_media', 'image_text'}:
                write('douyin/collection_status/'+receipt_name, json.dumps(receipt).encode())
            else:
                stale = root/'douyin/collection_status'/('old_'+receipt_name)
                stale.parent.mkdir(parents=True, exist_ok=True)
                stale.write_text(json.dumps(receipt))
            media_path = f'douyin/{kind}/123/'+('000.jpeg' if kind == 'images' else 'video.mp4')
            if outcome not in {'late', 'stale_file', 'missing_file', 'no_comments', 'no_media', 'image_text'}:
                write(media_path, b'post media')
            if outcome == 'stale_file':
                old_file = root/media_path
                old_file.parent.mkdir(parents=True, exist_ok=True)
                old_file.write_bytes(b'previous run media')
            if mode == 'creator':
                excluded = dict(item, aweme_id='456')
                write('douyin/collection_status/media-'+hashlib.sha256(b'456').hexdigest()+'.json',
                      json.dumps(dict(platform='dy', content_id='456', stage='media', status='complete')).encode())
                write(media_path.replace('/123/', '/456/'), b'other post media')
                write('douyin/jsonl/search_contents_1.jsonl', (json.dumps(item)+'\n'+json.dumps(excluded)+'\n').encode())
                write('douyin/jsonl/search_comments_1.jsonl', (''.join(json.dumps(c)+'\n' for c in comments)+json.dumps(dict(comments[0], aweme_id='456', comment_id='other'))+'\n').encode())
            spool.sync()
            adapter = MediaCrawlerAdapter.__new__(MediaCrawlerAdapter)
            seen = set()
            pipeline._collection_route_context = route
            def emit(final=False):
                adapter._emit_new_content(root, 'dy', seen, kwargs['content_callback'],
                    spool.run_id if mode == 'creator' else '', media_spool=spool, final=final)
            if outcome == 'late':
                for _ in range(5):
                    emit()
                    assert '123' not in seen
                    assert not list(root.glob('comment_media/*/manifest.json'))
                write(media_path, b'post media')
                spool.sync()
            if kwargs['content_callback'] is not None:
                emit(final=True)
                assert seen == ({'123', '456'} if mode == 'creator' else {'123'})
            else:
                command = kwargs['command']
                assert command[command.index('--stream_items')+1] == 'false'
                assert not list(observed['root'].glob('comment_media/*/manifest.json'))
                assert ingestion.stats_for_task(job_id)['ingested_count'] == 0
            output = adapter._load_platform_output(root, 'dy', spool.run_id)
            adapter._attach_current_media_evidence(output, spool)
            return output
    adapter = MediaCrawlerAdapter(account_store=accounts)
    monkeypatch.setattr(adapter, '_run_command', Crawler().run_command)
    real_run = adapter.run_creator if mode == 'creator' else adapter.run_search
    def collect(**kwargs):
        observed['root'] = kwargs['save_root'].resolve()
        if nested:
            kwargs['save_root'] = observed['root'] / (nested if isinstance(nested, str) else 'rotation-fixture')
        return real_run(**kwargs)
    monkeypatch.setattr(adapter, 'run_creator' if mode == 'creator' else 'run_search', collect)
    pipeline.crawler = adapter
    pipeline.run(SimpleNamespace(**config))
    assert jobs.get(job_id)['status'] != 'failed', jobs.get(job_id).get('error')
    if consumer:
        assert ingestion.stats_for_task(job_id)['ingested_count'] == 1
        return pipeline, observed['root'], item, comments, downloads
    manifest = load_binding(observed['root'], ordinary_binding(job_id, 'dy', item), fence=lambda: None)
    succeeds = outcome in {'complete', 'late', 'no_media'} or (outcome == 'image_text' and kind == 'videos')
    disabled = outcome in {'no_comments', 'media_disabled', 'comments_disabled', 'config_disabled'}
    if disabled:
        assert manifest is None
    else:
        assert manifest['resources'][0]['status'] == ('completed' if succeeds else 'budget_deferred')
    assert downloads == (['https://example.test/comment.jpg'] if succeeds else [])
    assert len(list(observed['root'].glob('comment_media/*/manifest.json'))) == (0 if disabled else 1)
    assert ingestion.stats_for_task(job_id)['ingested_count'] == 1


@pytest.mark.parametrize('mode', ['search', 'creator'])
@pytest.mark.parametrize('kind', ['images', 'videos'])
@pytest.mark.parametrize('outcome', ['complete', 'late', 'failed', 'stale', 'stale_file', 'missing_file', 'no_comments', 'no_media', 'image_text', 'media_disabled', 'comments_disabled', 'config_disabled'])
def test_ordinary_pipeline_spool_handoff(tmp_path, monkeypatch, mode, kind, outcome):
    _ordinary_pipeline_case(tmp_path, monkeypatch, mode, kind, outcome)


@pytest.mark.parametrize('kind', ['images', 'videos'])
def test_detail_delivery_carries_current_receipt_after_copy(tmp_path, monkeypatch, kind):
    from backend.audit_agent.ordinary_comment_media import required_media_state
    from backend.audit_agent.comment_media_delivery import prepare
    adapter = MediaCrawlerAdapter()
    state = tmp_path/'state'
    state.mkdir(mode=0o700)
    (state/'outputs').mkdir(mode=0o700)
    destination = tmp_path/'crawler'
    def run_command(*, command, save_root, **kwargs):
        spool = ChildOutputSpool.create(state, os.geteuid(), os.getegid(), save_root.resolve(), 100000, 50)
        paths = {
            'douyin/jsonl/detail_contents_1.jsonl': json.dumps({'aweme_id': '777'})+'\n',
            'douyin/jsonl/detail_comments_1.jsonl': json.dumps({'aweme_id': '777', 'comment_id': 'c', 'pictures': ['https://example.test/c']})+'\n',
            'douyin/collection_status/media-'+hashlib.sha256(b'777').hexdigest()+'.json': json.dumps(dict(platform='dy',content_id='777',stage='media',status='complete')),
            f'douyin/{kind}/777/'+('000.jpeg' if kind == 'images' else 'video.mp4'): 'original media',
        }
        for relative, text in paths.items():
            path = spool.child_root/relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        spool.sync()
        output = adapter._load_platform_output(save_root, 'dy', spool.run_id)
        adapter._attach_current_media_evidence(output, spool)
        return output
    monkeypatch.setattr(adapter, '_run_command', run_command)
    delivered = []
    def callback(contents, comments):
        item = contents[0]
        policy = dict(collect_media=True, image_urls=['image'] if kind == 'images' else [],
                      video_urls=['video'] if kind == 'videos' else [], image_limit=3, analysis_scope='all')
        assert required_media_state(destination, item, policy) == 'ready'
        assert item['source_keyword'] == 'source'
        assert 'media_handoff' not in json.dumps(item)
        def download(url, target, **kwargs):
            target.write_bytes(b'attachment')
            return DownloadResult(target)
        manifest = prepare(destination, ordinary_binding('job', 'dy', item), comments, CONFIG,
                           owner_id='owner', download=download, fence=lambda: None, route_available=True)
        delivered.append(manifest['resources'][0]['status'])
    adapter.run_detail('dy', '777', source_keyword='source', max_comments=10, max_concurrency=1,
        max_items_per_minute=5, get_sub_comment=False, save_root=destination, content_callback=callback)
    assert delivered == ['completed']


@pytest.mark.parametrize('mode,nonstream,nested', [('search', False, False), ('creator', False, False),
    ('search', True, False), ('search', False, True), ('creator', False, True), ('search', True, True),
    ('search', False, 'direct-recollection'), ('search', True, 'direct-recollection')])
def test_ordinary_producer_to_real_comment_consumer_and_reporting(tmp_path, monkeypatch, mode, nonstream, nested):
    """Use real decode, model contract, merge, evidence and report counts offline."""
    import requests
    from backend.audit_agent.qwen_client import QwenClient
    from backend.reporting.comment_statistics import snapshot_comment_coverage
    pipeline, crawl_root, item, comments, downloads = _ordinary_pipeline_case(
        tmp_path, monkeypatch, mode, 'images', 'complete', consumer=True, nonstream=nonstream, nested=nested)
    assert len(downloads) == 6
    pipeline.qwen = QwenClient()
    pipeline.translator = module.TranslationProcessor()
    calls = {'text': [], 'visual': []}
    def post(url, **kwargs):
        payload = kwargs['json']
        content = payload['messages'][-1]['content']
        if isinstance(content, str):
            supplied = json.loads(content.split('输入 JSON：\n', 1)[1])
            calls['text'].extend(c['source_text'] for c in supplied['comments'])
            result = {'comments': [dict(id=c['comment_id'], s=90, risk_level='high', rule_id='CR01',
                lib='fixture', t='文本风险', rb='文本已确认', q=c['source_text']) for c in supplied['comments']]}
        else:
            prompt = next(part['text'] for part in content if part['type'] == 'text')
            supplied = json.loads(prompt.rsplit('\n', 1)[1])
            calls['visual'].append(supplied)
            assert next(part['image_url']['url'] for part in content if part['type'] == 'image_url').startswith('data:')
            result = dict(resource_id=supplied['resource_id'], judgeable=True, reason='clear', findings=[
                dict(rule_id='rule.a', risk_level='high', reason='视觉已确认', visual_quote='图片风险',
                     frame_ids=supplied['frame_ids'][:1], judgeable=True)])
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({'choices': [{'message': {'content': json.dumps(result)},
                                                     'finish_reason': 'stop'}]}).encode()
        return response
    monkeypatch.setattr('backend.audit_agent.qwen_client.requests.post', post)
    def forbidden(*args, **kwargs):
        raise AssertionError('consumer must not download media')
    monkeypatch.setattr('backend.audit_agent.qwen_client.requests.get', forbidden)
    monkeypatch.setattr(module, 'download_url_with_error', forbidden)
    subjects = pipeline._build_subjects('dy', [item], comments, crawl_root.parent)
    assert len(subjects) == 1
    assert len(subjects[0].comment_media_manifest['resources']) == 6
    audited = pipeline._audit_comments(subjects[0], '正文上下文')
    by_id = {c['comment_id']: c for c in audited}
    assert set(by_id) == {'c', 'image-text', 'gif-text', 'child', 'partial'}
    assert by_id['child']['parent_comment_id'] == 'image-text'
    assert all(c['audit_status'] == 'completed' for cid, c in by_id.items() if cid != 'partial')
    assert by_id['c']['audit_source'] != 'local_empty'
    assert by_id['partial']['audit_status'] == 'failed'
    assert {f['evidence_kind'] for f in by_id['partial']['findings']} == {'text', 'media'}
    assert any(f['reason'] == '文本已确认' for f in by_id['partial']['findings'])
    animation = by_id['gif-text']['media_audits'][0]
    assert animation['kind'] == 'animation'
    assert animation['source_frame_count'] == 12 and len(animation['frames']) == 9
    assert len(calls['text']) == 4 and all(calls['text'])
    assert len(calls['visual']) == 5
    assert len([c for c in calls['visual'] if c['frame_ids']]) == 1
    evidence = pipeline._comment_evidence_items(audited)
    assert len(evidence) == 9
    for c in audited:
        assert all(f['comment_id'] == c['comment_id'] for f in c['findings'])
        assert all(f['evidence_id'].startswith('comment:'+c['comment_id']+'/finding:') for f in c['findings'])
    child_ids = {f['evidence_id'] for f in by_id['child']['findings']}
    assert child_ids <= {e['evidence_id'] for e in evidence}
    partial_ids = {f['evidence_id'] for f in by_id['partial']['findings']}
    assert partial_ids <= {e['evidence_id'] for e in evidence}
    stats = pipeline._comment_audit_stats(audited)
    coverage = snapshot_comment_coverage([{'comments': audited}])
    for result in (stats, coverage):
        assert (result['total'], result['completed'], result['failed']) == (5, 4, 1)
        assert result['incomplete_with_confirmed_risk'] == 1
        assert result['sampled_comments'] == 1
    # Local replay retains text/visual decisions and does not call either model.
    assert pipeline._audit_comments(subjects[0], '正文上下文') == audited
    assert len(calls['text']) == 4 and len(calls['visual']) == 5
