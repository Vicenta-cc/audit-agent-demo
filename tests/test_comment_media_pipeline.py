import copy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
import pytest
from backend.audit_agent.config import settings
from backend.audit_agent.models import AuditSubject
from backend.audit_agent.pipeline import AuditPipeline
from backend.audit_agent.comment_media_execution import execute_comment_media
from backend.domain.comment_audit import merge_comment_media, validate_media_response
from test_fusion_comment_boundary import pipeline, response


def media_comment(cid, count=1, failed=False):
    receipts=[]
    for i in range(count):
        resource=f'{cid}-r{i}'
        receipts.append(validate_media_response(dict(resource_id=resource,judgeable=True,reason='clear',findings=[
            dict(rule_id='rule.a',risk_level='high',reason='saved basis',visual_quote='visual text',frame_ids=[],judgeable=True)]),
            comment_id=cid,resource_id=resource,frame_ids=[],rule_ids={'rule.a'}))
    if failed:
        receipts.append(dict(resource_id='missing',audit_status='failed'))
    return merge_comment_media(dict(comment_id=cid,content='body'),
        dict(audit_status='completed',risk_level='medium',risk_score=60,rule_id='rule.b',risk_basis='text basis'),
        receipts,rule_ids={'rule.a','rule.b'})


def evidence(p, comments):
    return {'evidence_catalog':p._comment_evidence_items(comments)}


def test_failed_parent_keeps_all_findings_and_fusion_cannot_rejudge(pipeline):
    pipeline.rule_snapshot['stage_routes']['comment_audit']=['rule.a','rule.b']
    c=media_comment('c',2,True)
    idx=evidence(pipeline,[c]); assert len(idx['evidence_catalog'])==3
    assert pipeline._comment_audit_stats([c])['completed']==0
    subject=AuditSubject('dy','post','','title','desc',{},[],[],[])
    prompt=pipeline._render_compact_fusion_prompt(subject,idx,[c])
    visible=pipeline._fusion_visible_ids(prompt)
    assert len(visible)==3
    for field, value in [('reason','changed'),('rule_id','rule.c'),('risk_level','none'),('exemption_basis','new exemption')]:
        raw=response([next(iter(visible))],level='high');raw['evidence_items'][0][field]=value
        clean=pipeline._validate_v2_fusion_contract(raw,idx,visible_evidence_ids=visible)
        normalized=pipeline._normalize_evidence_items(clean,subject,idx,comments=[c])
        assert len(normalized)==3
        assert {x['reason'] for x in normalized}=={'saved basis','text basis'}
        assert all(x.get('exemption_basis','')=='' for x in normalized)
        assert all(x['text']=='visual text' for x in normalized if x.get('evidence_kind')=='media')


def test_top_k_counts_parents_not_findings(pipeline):
    pipeline.rule_snapshot['stage_routes']['comment_audit']=['rule.a','rule.b']
    comments=[media_comment('many',20)]+[media_comment(str(i)) for i in range(20)]
    idx=evidence(pipeline,comments)
    subject=AuditSubject('dy','post','','title','desc',{},[],[],[])
    with patch.object(settings,'fusion_prompt_max_chars',100000):
        prompt=pipeline._render_compact_fusion_prompt(subject,idx,comments)
    data=json.loads(prompt.split('\n输入 JSON：\n')[1])
    assert len(data['top_comments'])==20
    assert len({c['comment_id'] for c in data['top_comments']})==20
    assert len(data['evidence_catalog'])>20
    cleaned=pipeline._validate_v2_fusion_contract(response(level='high'),idx,visible_evidence_ids=pipeline._fusion_visible_ids(prompt))
    assert len(cleaned['evidence_items'])==len(idx['evidence_catalog'])


def test_local_consumer_resume_and_changed_hash(tmp_path,monkeypatch):
    import backend.audit_agent.comment_media_execution as execution
    source=tmp_path/'source.png';Image.new('RGB',(20,20),'red').save(source)
    resource=dict(comment_id='c',source_text='',resource_id='r',status='completed',local_path=str(source),sha256=sha256(source.read_bytes()).hexdigest())
    subject=AuditSubject('dy','post','','title','desc',{},[],[],[])
    subject.comment_media_manifest=dict(identity={'post':'post'},resources=[resource])
    config=dict(max_seconds=90,max_requests=2,rule_ids=['rule.a'],decode_budget=dict(max_bytes=10000,max_pixels=10000,max_total_pixels=50000,max_frames=100,max_seconds=5,max_output_bytes=10000))
    calls=[]
    def audit(prepared,**kwargs):
        calls.append(prepared['path']);kwargs['before_request'](1)
        return dict(resource_id='r',audit_status='completed',attempts_used=1,contract_version='comment-media-v1',findings=[])
    monkeypatch.setattr(execution,'audit_comment_media',audit)
    kwargs=dict(subject=subject,root=tmp_path,profile={'comment_media_config':config},media_summary='',check_active=lambda:None)
    comment=dict(comment_id='c',content='')
    result=execute_comment_media(comment,dict(audit_status='completed',audit_source='local_empty'),**kwargs)
    assert result['audit_status']=='completed' and result['audit_source']!='local_empty'
    execute_comment_media(comment,dict(audit_status='completed'),**kwargs)
    assert len(calls)==1
    source.write_bytes(b'changed')
    failed=execute_comment_media(comment,dict(audit_status='completed'),**kwargs)
    assert failed['audit_status']=='failed' and len(calls)==1


def test_comment_entry_preserves_text_and_successful_media_on_resume(tmp_path,monkeypatch,pipeline):
    import backend.audit_agent.comment_media_execution as execution
    import backend.audit_agent.pipeline as module
    source=tmp_path/'source.png';Image.new('RGB',(20,20),'red').save(source)
    subject=AuditSubject('dy','post','','title','desc',{},[],[],[{'comment_id':'c','content':'body','pictures':'https://example/image'}])
    subject.comment_media_manifest=dict(identity={'post':'post'},resources=[dict(comment_id='c',source_text='body',
        resource_id='r',status='completed',local_path=str(source),sha256=sha256(source.read_bytes()).hexdigest())])
    config=dict(max_seconds=90,max_requests=2,rule_ids=['rule.a'],decode_budget=dict(max_bytes=10000,max_pixels=10000,max_total_pixels=50000,max_frames=100,max_seconds=5,max_output_bytes=10000))
    pipeline.prompt_profile_snapshot['comment_media_config']=config
    pipeline.translator=SimpleNamespace(should_translate=lambda *_:False)
    pipeline._assert_authoritative_provider_healthy=lambda:None
    pipeline._begin_subject_audit=lambda:None
    pipeline._pack_v2_comment_audit_batches=lambda subject,summary,comments,**kw:([comments] if comments else [],{})
    calls={'text':0,'media':0}
    def batch(subject,summary,comments,**kw):
        calls['text']+=1
        return {'c':dict(audit_status='completed',risk_level='high',risk_score=90,rule_id='rule.a',risk_basis='saved text')}
    pipeline._audit_comment_batch_with_fallback=batch
    def audit(prepared,**kwargs):
        calls['media']+=1;kwargs['before_request'](1)
        return dict(resource_id='r',audit_status='completed',attempts_used=1,contract_version='comment-media-v1',findings=[])
    monkeypatch.setattr(execution,'audit_comment_media',audit)
    monkeypatch.setattr(module.job_store,'log',lambda *a,**kw:None)
    monkeypatch.setattr(settings,'outputs_dir',tmp_path)
    first=pipeline._audit_comments(subject,'summary')
    second=pipeline._audit_comments(subject,'summary')
    assert calls=={'text':1,'media':1}
    assert first==second and first[0]['risk_level']=='high'
    assert first[0]['audit_source']=='comment_media'


def test_consumer_cancellation_is_not_an_attachment_failure(tmp_path,monkeypatch):
    import backend.audit_agent.comment_media_execution as execution
    source=tmp_path/'source.png';Image.new('RGB',(20,20)).save(source)
    subject=AuditSubject('dy','post','','title','desc',{},[],[],[])
    subject.comment_media_manifest=dict(identity={},resources=[dict(comment_id='c',source_text='',resource_id='r',
        status='completed',local_path=str(source),sha256=sha256(source.read_bytes()).hexdigest())])
    config=dict(max_requests=2,rule_ids=['rule.a'],decode_budget=dict(max_bytes=10000,max_pixels=10000,max_total_pixels=50000,max_frames=100,max_seconds=5,max_output_bytes=10000))
    def cancel(*a,**kw): raise InterruptedError('cancelled')
    monkeypatch.setattr(execution,'prepare_comment_media',cancel)
    with pytest.raises(InterruptedError):
        execute_comment_media({'comment_id':'c'}, {},subject=subject,root=tmp_path,
            profile={'comment_media_config':config},media_summary='',check_active=lambda:None)
    assert not list((tmp_path/'comment_media_receipts').glob('*.json'))


def test_xhs_keeps_text_scope_even_with_media_manifest(tmp_path,monkeypatch,pipeline):
    import backend.audit_agent.comment_media_execution as execution
    import backend.audit_agent.pipeline as module
    subject=AuditSubject('xhs','post','','title','desc',{},[],[],[{'comment_id':'c','content':'','pictures':'https://example/image'}])
    subject.comment_media_manifest={'identity':{},'resources':[{'comment_id':'c','resource_id':'r'}]}
    pipeline.prompt_profile_snapshot['comment_media_config']={'platform':'dy'}
    pipeline.translator=SimpleNamespace(should_translate=lambda *_:False)
    pipeline._assert_authoritative_provider_healthy=lambda:None
    pipeline._begin_subject_audit=lambda:None
    pipeline._pack_v2_comment_audit_batches=lambda *a,**kw:([],{})
    def forbidden(*args,**kwargs): raise AssertionError('XHS must not enter media execution')
    monkeypatch.setattr(execution,'execute_comment_media',forbidden)
    monkeypatch.setattr(module.job_store,'log',lambda *a,**kw:None)
    monkeypatch.setattr(settings,'outputs_dir',tmp_path)
    result=pipeline._audit_comments(subject,'summary')
    assert result[0]['audit_source']=='local_empty'
    assert 'media_contract_version' not in result[0]
