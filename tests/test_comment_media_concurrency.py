"""Fixed local fixtures: real account file leases, no platform/network/model traffic."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from hashlib import sha256
from types import SimpleNamespace
import json
import time

from PIL import Image
import pytest
from backend.audit_agent.comment_media import DecodeBudget, prepare_comment_media
from backend.audit_agent.comment_media_audit import audit_comment_media
from backend.audit_agent.comment_media_delivery import prepare
from backend.audit_agent.asset_utils import DownloadResult
from backend.audit_agent.config import settings
from backend.task_admission.resources import account_lease

CONFIG=dict(download_max_bytes=8*1024*1024,download_seconds=30,download_attempts=2,
            post_max_resources=100,task_max_resources=600,task_max_bytes=512*1024*1024)
DECODE=DecodeBudget(8*1024*1024,16000000,256000000,500,15,8*1024*1024)


def fixture_media(root, animated=False):
    source=root/('source.gif' if animated else 'source.png')
    a=Image.new('RGB',(20,20),'red')
    if animated:
        a.save(source,save_all=True,append_images=[Image.new('RGB',(20,20),'blue')],duration=[100,250])
    else:
        a.save(source)
    return prepare_comment_media(source,root/'prepared',budget=DECODE,check_active=lambda:None,
                                 expected_hash=sha256(source.read_bytes()).hexdigest())


def visual(prepared, call):
    config=dict(strategy='visual_only',model='fixed-fixture',prompt='fixture',rule_ids=['R'],
                max_requests=2,max_seconds=10,max_tokens=3000,max_prompt_chars=12000,
                transport=dict(mode='direct',base_url=settings.dashscope_base_url),
                decode_budget=dict(max_output_bytes=8*1024*1024))
    def response(*a,**k):
        call()
        return dict(resource_id='r',judgeable=True,reason='fixture',findings=[])
    client=SimpleNamespace(enabled=True,analyze_image=response,last_raw_response=lambda:{})
    return audit_comment_media(prepared,comment_id='c',resource_id='r',context='',frozen_config=config,
                              attempts_used=0,before_request=lambda n:None,check_active=lambda:None,client=client)


def test_three_independent_accounts_progress_while_visual_blocks(tmp_path,monkeypatch):
    # Same account_lease/file lock as baseline test_task_concurrency. Mock only
    # external account-health authority; ownership authorization is not tested here.
    monkeypatch.setattr(settings,'crawler_browser_profile_root',tmp_path/'profiles')
    monkeypatch.setattr(settings,'use_remote_vlm',False)
    monkeypatch.setattr('backend.task_admission.resources._check_fresh_account',lambda *a,**k:True)
    prepared=fixture_media(tmp_path)
    blocked=Event(); release=Event(); progressed=[Event(),Event()]
    def a():
        with account_lease('dy','a') as acquired:
            assert acquired
            def call():
                blocked.set()
                assert release.wait(5)
            return visual(prepared,call)
    def other(account,event):
        with account_lease('dy',account) as acquired:
            assert acquired
            event.set()  # deterministic collection response is now available
            return visual(prepared,lambda:None)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first=pool.submit(a)
        try:
            assert blocked.wait(3)
            rest=[pool.submit(other,key,event) for key,event in zip(['b','c'],progressed)]
            assert all(event.wait(3) for event in progressed)
            with account_lease('dy','a') as acquired:
                assert not acquired
            assert all(f.result(timeout=3)['audit_status']=='completed' for f in rest)
        finally:
            release.set()
        assert first.result(timeout=3)['audit_status']=='completed'


def test_failed_and_cancelled_producers_do_not_block_other_task(tmp_path):
    comments=[dict(comment_id='c',pictures=['https://fixture.invalid/a'])]
    def run(key,mode):
        def download(url,target,**kw):
            if mode=='404': return DownloadResult(None,'HTTP 404',404)
            if mode=='cancel': raise InterruptedError('cancelled')
            target.write_bytes(b'local');kw['on_bytes'](5)
            return DownloadResult(target)
        return prepare(tmp_path/key,dict(job_id=key,platform='dy',content_key='post'),comments,CONFIG,
                       owner_id=key,download=download,fence=lambda:None,route_available=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        a,b,c=[pool.submit(run,*args) for args in [('a','404'),('b','cancel'),('c','ok')]]
        assert a.result()['resources'][0]['status']=='failed'
        with pytest.raises(InterruptedError):b.result()
        assert c.result()['resources'][0]['status']=='completed'


def test_ordinary_required_deferred_is_not_success(tmp_path):
    result=prepare(tmp_path,dict(job_id='a',platform='dy',content_key='post'),
                   [dict(comment_id='c',pictures=['https://fixture.invalid/a'])],CONFIG,owner_id='a',
                   download=lambda *a,**k:pytest.fail('must not download'),fence=lambda:None,
                   route_available=False,deferred_reason='post_required_not_ready')
    assert result['resources'][0]['status']=='budget_deferred'
    assert result['resources'][0]['error']=='post_required_not_ready'
