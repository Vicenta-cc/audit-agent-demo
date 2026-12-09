"""Actual Crawler serialization through download, decode and media receipts."""
import io
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

from PIL import Image
import pytest

from backend.audit_agent.asset_utils import DownloadResult
from backend.audit_agent.comment_media_delivery import prepare, resources
from backend.audit_agent import comment_media_execution as execution
from test_comment_media_delivery import compiled_download_config


@pytest.mark.parametrize('encoding', ['delimited', 'json', 'list'])
def test_url_commas_remain_part_of_one_attachment(encoding):
    urls = ['https://fixture.invalid/photo?crop=0,0&signature=a,b',
            'https://fixture.invalid/second,part.png']
    pictures = {'delimited': ', '.join(urls), 'json': json.dumps(urls), 'list': urls}[encoding]
    rows = resources([dict(comment_id='c', pictures=pictures)], 'post')
    assert [row['url'] for row in rows] == urls
    assert len({row['resource_id'] for row in rows}) == 2


def test_real_crawler_pictures_reach_download_and_audit_unchanged(tmp_path, monkeypatch):
    urls = ['https://fixture.invalid/first.png?crop=0,0',
            'https://fixture.invalid/second.png?signature=a,b']
    script = '''
import asyncio,json,sys
from pathlib import Path
from store.douyin import DouyinStoreFactory,update_dy_aweme_comment
rows=[]
class Sink:
    async def store_comment(self,comment_item): rows.append(comment_item)
DouyinStoreFactory.create_store=staticmethod(Sink)
asyncio.run(update_dy_aweme_comment('post',json.loads(sys.stdin.read())))
Path(sys.argv[1]).write_text(json.dumps(rows))
'''
    saved = tmp_path / 'crawler-comments.json'
    result = subprocess.run([os.environ['MEDIACRAWLER_PYTHON'], '-c', script, str(saved)],
        cwd=os.environ['MEDIACRAWLER_DIR'], input=json.dumps(dict(aweme_id='post', cid='c',
            text='comment body', image_list=[dict(origin_url=dict(url_list=[url])) for url in urls])),
        text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    comments = json.loads(saved.read_text())
    png = io.BytesIO()
    Image.new('RGB', (20, 20), 'red').save(png, format='PNG')
    requested, reviewed = [], []
    def download(url, target, **_):
        requested.append(url)
        target.write_bytes(png.getvalue())
        return DownloadResult(target)
    manifest = prepare(tmp_path / 'task', dict(job_id='task', platform='dy', content_key='post'),
        comments, compiled_download_config(), owner_id='owner', download=download,
        fence=lambda: None, route_available=True)
    assert requested == urls
    assert [row['url'] for row in manifest['resources']] == urls
    config = dict(max_seconds=90, max_requests=2, rule_ids=['rule.a'], decode_budget=dict(
        max_bytes=10000, max_pixels=10000, max_total_pixels=50000,
        max_frames=100, max_seconds=5, max_output_bytes=10000))
    subject = SimpleNamespace(platform='dy', note_id='post', title='title', desc='desc',
                              comment_media_manifest=manifest)
    def audit(prepared, **kwargs):
        assert Path(prepared['path']).is_file()
        reviewed.append(kwargs['resource_id'])
        kwargs['before_request'](1)
        return dict(resource_id=kwargs['resource_id'], audit_status='completed', attempts_used=1,
                    contract_version='comment-media-v1', findings=[])
    monkeypatch.setattr(execution, 'audit_comment_media', audit)
    kwargs = dict(subject=subject, root=tmp_path / 'task', profile={'comment_media_config': config},
                  media_summary='', check_active=lambda: None)
    text = dict(audit_status='completed', findings=[])
    first = execution.execute_comment_media(comments[0], text, **kwargs)
    assert len(first['media_audits']) == 2
    assert all(row['audit_status'] == 'completed' for row in first['media_audits'])
    assert reviewed == [row['resource_id'] for row in manifest['resources']]
    assert execution.execute_comment_media(comments[0], text, **kwargs) == first
    assert len(reviewed) == 2
