from pathlib import Path
from backend.audit_agent.comment_media_delivery import prepare, load_binding
from backend.audit_agent.asset_utils import DownloadResult

CONFIG=dict(download_max_bytes=1024,download_seconds=30,download_attempts=2,post_max_resources=100,task_max_resources=600,task_max_bytes=4096)
BINDING=dict(job_id='task',platform='dy',content_key='post')
COMMENTS=[dict(comment_id='c',content='',pictures=['https://example.test/a'])]


def compiled_download_config():
    from backend.rulesets.compiler import _comment_media_config
    return _comment_media_config({'ruleset': {'domain': 'test', 'audit_goal': 'test'},
        'categories': [], 'rules': []}, [])


def test_compiled_policy_succeeds_on_third_attempt_and_replays_locally(tmp_path):
    calls=[]
    def download(url,target,**budget):
        calls.append(url)
        if len(calls)<3:
            return DownloadResult(None,'HTTP 503',503,0)
        target.write_bytes(b'ok')
        return DownloadResult(target)
    config=compiled_download_config()
    result=prepare(tmp_path,BINDING,COMMENTS,config,owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert len(calls)==3
    assert result['resources'][0]['status']=='completed'
    assert len(result['resources'][0]['attempts'])==3
    replay=prepare(tmp_path,BINDING,COMMENTS,config,owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert len(calls)==3
    assert replay['resources'][0]['sha256']==result['resources'][0]['sha256']


def test_compiled_policy_skips_after_three_failures_and_continues(tmp_path):
    calls=[]
    comments=[dict(comment_id='c',pictures=['https://example.test/a','https://example.test/b'])]
    def download(url,target,**budget):
        calls.append(url)
        if url.endswith('/a'):
            return DownloadResult(None,'HTTP 503',503,0)
        target.write_bytes(b'ok')
        return DownloadResult(target)
    result=prepare(tmp_path,BINDING,comments,compiled_download_config(),owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert calls==['https://example.test/a']*3+['https://example.test/b']
    failed,completed=result['resources']
    assert failed['status']=='failed'
    assert failed['error']=='HTTP 503'
    assert len(failed['attempts'])==3
    assert completed['status']=='completed'


def test_compiled_policy_shares_45_second_deadline_across_attempts(tmp_path,monkeypatch):
    from backend.audit_agent import comment_media_delivery as delivery
    clock=[100.0];deadlines=[]
    monkeypatch.setattr(delivery.time,'time',lambda:clock[0])
    monkeypatch.setattr(delivery.time,'monotonic',lambda:clock[0])
    def download(url,target,**budget):
        deadlines.append(budget['deadline'])
        clock[0]+=23
        return DownloadResult(None,'HTTP 503',503,0)
    result=prepare(tmp_path,BINDING,COMMENTS,compiled_download_config(),owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert deadlines==[145.0,145.0]
    assert result['resources'][0]['status']=='budget_deferred'
    assert result['resources'][0]['error']=='download_deadline'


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
    assert result['resources'][0]['error']=='HTTP 404'
    assert load_binding(tmp_path,BINDING,fence=lambda:None)['resources'][0]['error']=='HTTP 404'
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


def test_retry_after_wait_is_persisted_and_deadline_bounded(tmp_path,monkeypatch):
    from backend.audit_agent import comment_media_delivery as delivery
    clock=[100.0]; sleeps=[]; calls=[]
    monkeypatch.setattr(delivery.time,'time',lambda:clock[0])
    def sleep(seconds):
        sleeps.append(seconds);clock[0]+=seconds
    monkeypatch.setattr(delivery.time,'sleep',sleep)
    def download(url,target,**kwargs):
        calls.append(clock[0])
        if len(calls)==1:return DownloadResult(None,'HTTP 429',429,0.2)
        target.write_bytes(b'ok');return DownloadResult(target)
    result=prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=download,fence=lambda:None,route_available=True)
    assert calls[1]-calls[0] >= 0.2-1e-8
    assert max(sleeps)<=0.05
    assert result['resources'][0]['attempts'][0]['retry_at']==100.2


def test_cancel_during_retry_after_never_sends_second_request(tmp_path,monkeypatch):
    import pytest
    from backend.audit_agent import comment_media_delivery as delivery
    stopped=[False];calls=[]
    monkeypatch.setattr(delivery.time,'sleep',lambda seconds:stopped.__setitem__(0,True))
    def fence():
        if stopped[0]:raise InterruptedError('cancelled')
    def download(*args,**kwargs):
        calls.append(1);return DownloadResult(None,'HTTP 429',429,2)
    with pytest.raises(InterruptedError):
        prepare(tmp_path,BINDING,COMMENTS,CONFIG,owner_id='owner',download=download,fence=fence,route_available=True)
    assert calls==[1]


def test_invalid_attachment_url_does_not_become_route_configuration_error(tmp_path):
    import pytest
    comments = [dict(comment_id='c', content='', pictures=['', 'file:///tmp/source', 'https://host:bad/x', {'url_list': []}])]
    result = prepare(tmp_path, BINDING, comments, CONFIG, owner_id='owner',
        download=lambda *a, **kw: pytest.fail('invalid attachment requested a route'), fence=lambda: None, route_available=True)
    assert len(result['resources']) == 4
    assert all(r['status'] == 'failed' and r['error'] == 'invalid_attachment_url' for r in result['resources'])
    assert not list(tmp_path.rglob('*.intent.json'))
