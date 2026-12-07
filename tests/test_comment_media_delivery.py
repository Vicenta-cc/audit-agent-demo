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


def test_unknown_attempt_conservatively_consumes_resource_budget(tmp_path):
    import pytest
    calls=[]
    def crashed(*args,**kwargs):
        calls.append(1)
        raise InterruptedError('execution lost')
    with pytest.raises(InterruptedError):
        prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=crashed,fence=lambda:None,route_available=True)
    result=prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=crashed,fence=lambda:None,route_available=True)
    assert calls==[1]
    assert result['resources'][0]['status']=='budget_deferred'
    assert result['resources'][0]['error']=='attempt_result_unknown_budget_consumed'


def test_task_resource_budget_shared_between_producers(tmp_path):
    config=dict(CONFIG,task_max_resources=1)
    def download(url,target,**kwargs):
        target.write_bytes(b'local')
        return DownloadResult(target)
    first=prepare(tmp_path/'crawler',BINDING,COMMENTS,config,owner_id='owner',download=download,fence=lambda:None,route_available=True,task_root=tmp_path)
    second=prepare(tmp_path/'crawler'/'geographic',dict(BINDING,content_key='other'),COMMENTS,config,owner_id='owner',download=download,fence=lambda:None,route_available=True,task_root=tmp_path)
    assert first['resources'][0]['status']=='completed'
    assert second['resources'][0]['status']=='budget_deferred'


def test_permission_error_preserved(tmp_path):
    import pytest
    from backend.audit_agent.crawler_route import CollectionRouteError
    def denied(*a,**k):
        raise CollectionRouteError('SUPPLEMENT_DEFERRED')
    with pytest.raises(CollectionRouteError):
        prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=denied,fence=lambda:None,route_available=True)
    assert not list(tmp_path.rglob('manifest.json'))


def test_source_text_and_id_follow_audit_normalization():
    from backend.audit_agent.comment_media_delivery import resources
    rows=resources([dict(id='legacy-id',text='  source text  ',pictures=['url']),
                    dict(content=' second ',pictures=['url'])],'post')
    assert [(r['comment_id'],r['source_text']) for r in rows]==[
        ('legacy-id','source text'),('post:comment:2','second')]


def test_lost_health_prevents_late_receipt_publication(tmp_path,monkeypatch):
    import pytest
    from contextlib import contextmanager
    from backend.investigation_creation import execution_health
    active=[True]
    @contextmanager
    def guard(health=None):
        if not active[0]:
            raise InterruptedError('claim replaced')
        yield
    monkeypatch.setattr(execution_health,'commit_guard',guard)
    def download(url,target,**kwargs):
        target.write_bytes(b'local')
        active[0]=False
        return DownloadResult(target)
    with pytest.raises(InterruptedError):
        prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert not list(tmp_path.rglob('*.receipt.json'))
    assert not list(tmp_path.rglob('manifest.json'))
