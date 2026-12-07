from pathlib import Path
from backend.audit_agent.comment_media_delivery import prepare, load_binding
from backend.audit_agent.asset_utils import DownloadResult

CONFIG=dict(download_max_bytes=1024,download_seconds=30,download_attempts=2,post_max_resources=100,task_max_resources=600,task_max_bytes=4096)
BINDING=dict(job_id='task',platform='dy',content_key='post')
COMMENTS=[dict(comment_id='c',content='',pictures=['https://example.test/a'])]


def test_retry_receipt_and_local_replay(tmp_path):
    calls=[]
    def download(url,target,**budget):
        calls.append(url)
        if len(calls)==1:
            return DownloadResult(None,'HTTP 503',503)
        target.write_bytes(b'local')
        budget['on_bytes'](5)
        return DownloadResult(target)
    result=prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert len(calls)==2
    assert result['resources'][0]['status']=='completed'
    assert len(result['resources'][0]['attempts'])==2
    prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=lambda *a,**k: (_ for _ in ()).throw(AssertionError()),fence=lambda:None,route_available=True)
    replay=load_binding(tmp_path,BINDING,fence=lambda:None)
    Path(replay['resources'][0]['local_path']).write_bytes(b'changed')
    assert load_binding(tmp_path,BINDING,fence=lambda:None)['resources'][0]['status']=='failed'


def test_404_not_retried_and_deferred_no_download(tmp_path):
    calls=[]
    def download(*a,**k):
        calls.append(1)
        return DownloadResult(None,'HTTP 404',404)
    result=prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert calls==[1]
    assert result['resources'][0]['status']=='failed'
    result=prepare(tmp_path,dict(BINDING,content_key='other'),COMMENTS,CONFIG,owner_id='owner',download=download,fence=lambda:None,route_available=False)
    assert calls==[1]
    assert result['resources'][0]['status']=='budget_deferred'
