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


@pytest.mark.parametrize('image_format', ['PNG', 'HEIC'])
def test_local_consumer_resume_and_changed_hash(tmp_path,monkeypatch,image_format):
    import backend.audit_agent.comment_media_execution as execution
    source=tmp_path/'source.png'
    if image_format == 'HEIC':
        from test_comment_media_heic import write_heic
        write_heic(source, primary=1)
    else:
        Image.new('RGB',(20,20),'red').save(source)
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
    receipt = result['media_audits'][0]
    assert receipt['revision'] == execution.REVISION
    assert receipt['source_frame_count'] == (None if image_format == 'HEIC' else 1)
    assert receipt['time_basis'] == ('primary_image' if image_format == 'HEIC' else 'frame_index')
    if image_format == 'HEIC':
        assert receipt['source_format'] == 'HEIC' and receipt['primary_image_index'] == 1
        assert result['coverage_summary']['heic_primary_images'] == 1
    execute_comment_media(comment,dict(audit_status='completed'),**kwargs)
    assert len(calls)==1
    source.write_bytes(b'changed')
    failed=execute_comment_media(comment,dict(audit_status='completed'),**kwargs)
    assert failed['audit_status']=='failed' and len(calls)==1
    config['decode_revision'] = 'unsupported-future-revision'
    incompatible=execute_comment_media(comment,dict(audit_status='completed'),**kwargs)
    assert incompatible['media_audits'][0]['reason']=='decode_revision_mismatch'
    assert len(calls)==1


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


def test_oversized_image_keeps_text_risk_and_other_attachment(tmp_path, monkeypatch):
    import struct
    import zlib
    import backend.audit_agent.comment_media_execution as execution
    source = tmp_path / 'oversized.png'
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    source.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 30000, 30000, 8, 2, 0, 0, 0)) + chunk(b'IDAT', b'') + chunk(b'IEND', b''))
    good = tmp_path / 'good.png'
    Image.new('RGB', (10, 10), 'red').save(good)
    subject = AuditSubject('dy', 'post', '', 'title', 'desc', {}, [], [], [])
    subject.comment_media_manifest = dict(identity={'post': 'post'}, resources=[
        dict(comment_id='c', source_text='body', resource_id=path.stem, status='completed',
             local_path=str(path), sha256=sha256(path.read_bytes()).hexdigest()) for path in (source, good)])
    config = dict(max_seconds=90, max_requests=2, rule_ids=['rule.a'], decode_budget=dict(
        max_bytes=10000, max_pixels=10000, max_total_pixels=50000, max_frames=100, max_seconds=5, max_output_bytes=10000))
    reviewed = []
    def audit(prepared, **kwargs):
        reviewed.append(kwargs['resource_id'])
        kwargs['before_request'](1)
        return dict(resource_id=kwargs['resource_id'], audit_status='completed', attempts_used=1,
                    contract_version='comment-media-v1', findings=[])
    monkeypatch.setattr(execution, 'audit_comment_media', audit)
    result = execute_comment_media(dict(comment_id='c', content='body'), dict(audit_status='completed',
        risk_level='high', risk_score=90, rule_id='rule.a', risk_basis='saved text'), subject=subject,
        root=tmp_path, profile={'comment_media_config': config}, media_summary='', check_active=lambda: None)
    assert reviewed == ['good']
    assert result['audit_status'] == 'failed'
    assert result['risk_level'] == 'high'
    assert result['media_audits'][0]['reason'] == 'decode_failed:frame_pixel_budget'
    assert result['media_audits'][1]['audit_status'] == 'completed'
    assert result['findings'][0]['reason'] == 'saved text'


def test_comment_only_rule_survives_fusion_normalization(pipeline):
    pipeline.rule_snapshot['stage_routes'] = {'comment_audit': ['rule.a'], 'fusion_audit': ['rule.c']}
    c = media_comment('c')
    idx = evidence(pipeline, [c])
    subject = AuditSubject('dy', 'post', '', 'title', 'desc', {}, [], [], [])
    clean = pipeline._validate_v2_fusion_contract(response(level='high'), idx, visible_evidence_ids=set())
    normalized = pipeline._normalize_evidence_items(clean, subject, idx, comments=[c])
    for matches in (pipeline._normalize_rule_matches(clean), pipeline._infer_rule_matches_from_evidence_items(normalized)):
        assert len(matches) == 1
        assert matches[0]['rule_id'] == 'rule.a'
        assert matches[0]['evidence_ids'] == [normalized[0]['evidence_id']]
    forged = dict(clean, rule_matches=[{'rule_id': 'rule.a', 'evidence_ids': ['post:unrelated']}])
    assert pipeline._normalize_rule_matches(forged) == []
    assert pipeline._infer_rule_matches_from_evidence_items([dict(normalized[0], evidence_id='post:unrelated', primary_modality='vision')]) == []


def test_malformed_png_preserves_text_and_surrounding_media_findings(tmp_path, monkeypatch, pipeline):
    import struct
    import zlib
    import backend.audit_agent.comment_media_execution as execution
    import backend.audit_agent.pipeline as module

    paths = [tmp_path / f'{name}.png' for name in ('before', 'broken', 'after')]
    for path in paths:
        Image.new('RGB', (10, 10), 'red').save(path)
    data = paths[1].read_bytes()
    position = data.index(b'IEND') - 4
    kind, payload = b'zTXt', b'key\x00\x01bad'
    chunk = struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))
    paths[1].write_bytes(data[:position] + chunk + data[position:])
    # A real parser error during load, not a mocked decoder exception.
    with Image.open(paths[1]) as image:
        with pytest.raises(SyntaxError, match='Unknown compression method'):
            image.load()

    subject = AuditSubject('dy', 'post', '', 'title', 'desc', {}, [], [], [
        dict(comment_id='c', content='body', pictures=[f'https://fixture.invalid/{p.name}' for p in paths]),
        dict(comment_id='later', content='later comment'),
    ])
    subject.comment_media_manifest = dict(identity={'post': 'post'}, resources=[
        dict(comment_id='c', source_text='body', resource_id=path.stem, status='completed',
             local_path=str(path), sha256=sha256(path.read_bytes()).hexdigest()) for path in paths])
    pipeline.rule_snapshot['stage_routes']['comment_audit'] = ['rule.a']
    pipeline.prompt_profile_snapshot['comment_media_config'] = dict(
        max_seconds=90, max_requests=2, rule_ids=['rule.a'], decode_budget=dict(
            max_bytes=10000, max_pixels=10000, max_total_pixels=50000,
            max_frames=100, max_seconds=5, max_output_bytes=10000))
    pipeline.translator = SimpleNamespace(should_translate=lambda *_: False)
    pipeline._assert_authoritative_provider_healthy = lambda: None
    pipeline._begin_subject_audit = lambda: None
    pipeline._pack_v2_comment_audit_batches = lambda subject, summary, comments, **kw: ([comments] if comments else [], {})
    pipeline._audit_comment_batch_with_fallback = lambda subject, summary, comments, **kw: {
        c['comment_id']: dict(audit_status='completed', risk_level='high', risk_score=90,
            rule_id='rule.a', risk_basis='saved text') for c in comments}
    reviewed = []
    def audit(prepared, **kwargs):
        resource_id = kwargs['resource_id']
        reviewed.append(resource_id)
        kwargs['before_request'](1)
        result = validate_media_response(dict(resource_id=resource_id, judgeable=True, reason='clear', findings=[
            dict(rule_id='rule.a', risk_level='high', reason=f'{resource_id} media risk',
                 visual_quote='visual text', frame_ids=[], judgeable=True)]),
            comment_id='c', resource_id=resource_id, frame_ids=[], rule_ids={'rule.a'})
        return {**result, 'attempts_used': 1}
    monkeypatch.setattr(execution, 'audit_comment_media', audit)
    logs = []
    monkeypatch.setattr(module.job_store, 'log', lambda *a, **kw: logs.append(str(a) + str(kw)))
    monkeypatch.setattr(settings, 'outputs_dir', tmp_path)

    first = pipeline._audit_comments(subject, 'summary')
    by_id = {c['comment_id']: c for c in first}
    assert reviewed == ['before', 'after']
    assert by_id['later']['audit_status'] == 'completed'
    result = by_id['c']
    assert result['audit_status'] == 'failed' and result['risk_level'] == 'high'
    assert [r['audit_status'] for r in result['media_audits']] == ['completed', 'failed', 'completed']
    assert result['media_audits'][1]['reason'] == 'decode_failed:invalid_image_data'
    assert {f['reason'] for f in result['findings']} == {'saved text', 'before media risk', 'after media risk'}
    assert len(pipeline._comment_evidence_items([result])) == 3
    assert pipeline._comment_audit_stats(first)['failed'] == 1
    assert any('3/3' in line for line in logs)
    assert any('解码失败' in line for line in logs)
    assert any('耗时=' in line for line in logs)
    assert not any(str(tmp_path) in line or 'fixture.invalid' in line for line in logs)
    second = pipeline._audit_comments(subject, 'summary')
    assert first == second
    assert reviewed == ['before', 'after']


@pytest.mark.parametrize('text', ['', 'body'])
@pytest.mark.parametrize('partial', [False, True])
def test_missing_manifest_or_resource_is_gap_without_redownload(pipeline, tmp_path, monkeypatch, text, partial):
    import backend.audit_agent.pipeline as module
    from backend.audit_agent.comment_media_delivery import prepare, ordinary_binding
    monkeypatch.setattr(settings, 'outputs_dir', tmp_path)
    monkeypatch.setattr(module.job_store, 'log', lambda *a, **kw: None)
    monkeypatch.setattr(module, 'download_url_with_error', lambda *a, **kw: pytest.fail('consumer downloaded'))
    pipeline.prompt_profile_snapshot['comment_media_config'] = {'rule_ids': ['rule.a']}
    pipeline.translator = SimpleNamespace(should_translate=lambda *_: False)
    pipeline._assert_authoritative_provider_healthy = lambda: None
    pipeline._pack_v2_comment_audit_batches = lambda subject, summary, comments, **kw: ([comments] if comments else [], {})
    pipeline._audit_comment_batch_with_fallback = lambda subject, summary, comments, **kw: {
        'c': dict(audit_status='completed', risk_level='high', risk_score=80, rule_id='rule.a', risk_basis='saved text')}
    item = {'aweme_id': 'post', 'desc': 'post'}
    comments = [dict(aweme_id='post', comment_id='c', content=text, pictures=['https://fixture.invalid/comment.gif'])]
    root = tmp_path / pipeline.job_id
    if partial:
        prepare(root / 'crawler', ordinary_binding(pipeline.job_id, 'dy', item), [], {}, owner_id='owner',
                download=lambda *a, **kw: pytest.fail('unexpected download'), fence=lambda: None, route_available=False)
    subject = pipeline._build_subjects('dy', [item], comments, root, include_media=True)[0]
    result = pipeline._audit_comments(subject, '')[0]
    assert result['audit_status'] == 'failed' and result['audit_source'] != 'local_empty'
    assert result['media_audits'][0]['reason'] == ('attachment_receipt_missing' if partial else 'comment_media_not_prepared')
    assert result['risk_level'] == ('high' if text else 'unavailable')
    assert pipeline._comment_audit_stats([result])['failed'] == 1
    assert pipeline._audit_gaps[-1]['failed_resources'] == 1


@pytest.mark.parametrize('platform,include_media,configured', [('dy', False, True), ('dy', True, False), ('xhs', True, True)])
def test_missing_manifest_does_not_expand_disabled_or_historical_scope(pipeline, tmp_path, platform, include_media, configured):
    if configured:
        pipeline.prompt_profile_snapshot['comment_media_config'] = {'rule_ids': ['rule.a']}
    item = {'aweme_id': 'post', 'note_id': 'post'}
    comments = [{**item, 'comment_id': 'c', 'content': '', 'pictures': ['https://fixture.invalid/image']}]
    subject = pipeline._build_subjects(platform, [item], comments, tmp_path, include_media=include_media)[0]
    assert subject.comment_media_manifest is None


def test_many_media_findings_fit_fusion_budget_without_losing_saved_risks(pipeline, monkeypatch):
    import backend.audit_agent.pipeline as module
    pipeline.rule_snapshot['stage_routes']['comment_audit'] = ['rule.a', 'rule.b']
    pipeline.prompt_profile_snapshot['fusion_prompt_template'] = '固定审核规则。' * 800
    comments = [media_comment(str(i), 10) for i in range(30)]
    for comment in comments:
        for finding in comment['findings']:
            finding['reason'] = '已保存风险依据' * 60
    idx = evidence(pipeline, comments)
    subject = AuditSubject('dy', 'post', '', 'title', 'desc', {}, [], [], [])
    monkeypatch.setattr(settings, 'fusion_prompt_max_chars', 24000)
    monkeypatch.setattr(module.job_store, 'log', lambda *a, **kw: None)
    prompt = pipeline._render_compact_fusion_prompt(subject, idx, comments)
    assert len(prompt) <= 24000
    payload = json.loads(prompt.split('\n输入 JSON：\n')[1])
    assert len({c['comment_id'] for c in payload['top_comments']}) <= 20
    assert 'media_audits' not in prompt and 'input_hash' not in prompt
    clean = pipeline._validate_v2_fusion_contract(response(level='high'), idx,
        visible_evidence_ids=pipeline._fusion_visible_ids(prompt))
    assert len(clean['evidence_items']) == len(idx['evidence_catalog']) == 330
