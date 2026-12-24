from hashlib import sha256
import json
from unittest.mock import Mock

import pytest
import requests

from backend.audit_agent.comment_media_audit import audit_comment_media
from backend.audit_agent.config import settings
from backend.audit_agent.qwen_client import QwenClient, QwenProviderError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'use_remote_vlm', False)
    from PIL import Image
    path = tmp_path/'a.jpg'; Image.new('RGB', (10,10)).save(path)
    prepared = dict(path=str(path), input_hash=sha256(path.read_bytes()).hexdigest(), kind='static', frames=[], coverage='all_frames')
    config = dict(strategy='visual_only', model='frozen-model', prompt='frozen rules', rule_ids=['R'],
        max_requests=2, max_seconds=10, max_tokens=3000, max_prompt_chars=12000,
        transport=dict(mode='direct',base_url=settings.dashscope_base_url,provider_base_url=settings.dashscope_base_url),
        decode_budget=dict(max_output_bytes=100000))
    client = QwenClient(); client.api_key='test'
    calls=[]
    def run(**kw):
        return audit_comment_media(prepared, comment_id='c',resource_id='r',context='text',
            frozen_config=config, attempts_used=kw.pop('attempts_used',0),before_request=calls.append,
            check_active=lambda:None,client=client, **kw)
    return run, client, calls, prepared, config


def reply(content=None, status=200):
    r=requests.Response(); r.status_code=status
    data={'choices':[{'message':{'content':json.dumps(content or dict(resource_id='r',judgeable=True,reason='clear',findings=[]))},'finish_reason':'stop'}]}
    r._content=json.dumps(data).encode(); return r


def test_two_actual_http_attempts_and_frozen_parameters(setup, monkeypatch):
    run,client,calls,_,_=setup
    post=Mock(side_effect=[requests.ReadTimeout(),reply()]); monkeypatch.setattr('backend.audit_agent.qwen_client.requests.post',post)
    assert run()['audit_status']=='completed'
    assert calls==[1,2] and post.call_count==2
    assert post.call_args.kwargs['json']['model']=='frozen-model'
    assert post.call_args.kwargs['json']['max_tokens']==3000


def test_resume_budget_and_invalid_response_share_total(setup,monkeypatch):
    run,_,calls,_,_=setup
    post=Mock(return_value=reply({'bad':'shape'}));monkeypatch.setattr('backend.audit_agent.qwen_client.requests.post',post)
    assert run(attempts_used=1)['audit_status']=='failed'
    assert calls==[2] and post.call_count==1


def test_auth_not_retried(setup,monkeypatch):
    run,_,calls,_,_=setup
    post=Mock(return_value=reply(status=401));monkeypatch.setattr('backend.audit_agent.qwen_client.requests.post',post)
    with pytest.raises(QwenProviderError): run()
    assert calls==[1] and post.call_count==1


def test_no_mock_or_changed_file(setup):
    run,client,calls,prepared,_=setup
    client.api_key=''
    with pytest.raises(RuntimeError): run()
    assert calls==[]
    client.api_key='test'
    prepared['input_hash']='incorrect'
    with pytest.raises(ValueError,match='hash'):run()
    assert calls==[]


def test_remote_one_request_per_attempt_same_file(setup,monkeypatch):
    run,client,calls,_,config=setup
    monkeypatch.setattr(settings,'use_remote_vlm',True)
    config['transport'].update(mode='remote',base_url=settings.remote_inference_base_url)
    client.remote=Mock(enabled=True)
    client.remote.supports_comment_media.return_value=True
    client.remote.analyze_image.side_effect=[requests.ReadTimeout(),dict(resource_id='r',judgeable=True,reason='ok',findings=[])]
    assert run()['audit_status']=='completed'
    assert calls==[1,2]
    assert client.remote.analyze_image.call_count==2
    assert client.remote.analyze_image.call_args_list[0].args[0]==client.remote.analyze_image.call_args_list[1].args[0]
    assert client.remote.analyze_image.call_args.kwargs['compress_image'] is False


def test_frozen_compilation_keeps_model_and_comment_rule_scope(monkeypatch):
    from backend.rulesets.compiler import _comment_media_config
    monkeypatch.setattr(settings,'qwen_vl_model','first-model')
    config=_comment_media_config({'ruleset': {'domain': 'test', 'audit_goal': 'test'},
        'categories': [], 'rules':[{'rule_id':'comment-rule'}]}, ['comment-rule'])
    monkeypatch.setattr(settings,'qwen_vl_model','second-model')
    assert config['model']=='first-model'
    assert config['rule_ids']==['comment-rule']
    assert config['strategy']=='visual_only'
    from backend.audit_agent.comment_media import REVISION
    assert config['decode_revision']==REVISION
    assert config['max_requests']==2
    assert config['download_attempts']==3
    assert config['download_seconds']==45
    assert config['decode_budget']['max_frames']>9


def test_persist_failure_prevents_http(setup, monkeypatch):
    _,client,_,prepared,config=setup
    post=Mock();monkeypatch.setattr('backend.audit_agent.qwen_client.requests.post',post)
    def lost_token(_): raise RuntimeError('execution lost')
    with pytest.raises(RuntimeError,match='execution lost'):
        audit_comment_media(prepared,comment_id='c',resource_id='r',context='',frozen_config=config,
            attempts_used=0,before_request=lost_token,check_active=lambda:None,client=client)
    post.assert_not_called()


def test_remote_single_attempt_form_propagates_timeout_and_budget(monkeypatch):
    from backend.audit_agent.remote_inference import RemoteInferenceClient
    client=RemoteInferenceClient()
    post=Mock(return_value=reply());monkeypatch.setattr('backend.audit_agent.remote_inference.requests.post',post)
    client.analyze_image(b'local-bytes','prompt',compress_image=False,max_attempts=1,request_timeout=7)
    assert post.call_args.kwargs['data']['max_attempts']=='1'
    assert post.call_args.kwargs['data']['request_timeout']=='7'
    assert post.call_args.kwargs['timeout']==7


def test_changed_gateway_is_gap_without_vlm_request(setup,monkeypatch):
    run,client,calls,_,_=setup
    client.analyze_image=Mock()
    monkeypatch.setattr(settings,'dashscope_base_url','https://changed.invalid')
    assert run()['reason']=='configuration_gap'
    assert calls==[]
    client.analyze_image.assert_not_called()


def test_old_remote_server_is_gap_without_vlm_request(setup,monkeypatch):
    run,client,calls,_,config=setup
    monkeypatch.setattr(settings,'use_remote_vlm',True)
    config['transport'].update(mode='remote',base_url=settings.remote_inference_base_url)
    client.remote=Mock(enabled=True)
    client.remote.supports_comment_media.return_value=False
    assert run()['reason']=='configuration_gap'
    assert calls==[]
    client.remote.analyze_image.assert_not_called()


@pytest.mark.parametrize('body,expected', [
    ({'ok':True},False),
    ({'capabilities':['comment_media_single_attempt_v1'],'vision_provider_base_url':'wrong'},False),
    ({'capabilities':['comment_media_single_attempt_v1'],'vision_provider_base_url':'frozen'},True),
])
def test_remote_health_capability_and_provider_binding(monkeypatch,body,expected):
    from backend.audit_agent.remote_inference import RemoteInferenceClient
    client=RemoteInferenceClient()
    response=Mock();response.json.return_value=body
    get=Mock(return_value=response);post=Mock()
    monkeypatch.setattr('backend.audit_agent.remote_inference.requests.get',get)
    monkeypatch.setattr('backend.audit_agent.remote_inference.requests.post',post)
    assert client.supports_comment_media(provider_base_url='frozen',timeout=3) is expected
    assert get.call_count==1
    post.assert_not_called()


@pytest.mark.parametrize('status', [401, 403])
def test_remote_capability_auth_error_propagates_without_model_attempt(setup, monkeypatch, status):
    run, client, calls, _, config = setup
    monkeypatch.setattr(settings, 'use_remote_vlm', True)
    config['transport'].update(mode='remote', base_url=settings.remote_inference_base_url)
    client.remote = Mock(enabled=True)
    error = requests.HTTPError('unauthorized', response=reply(status=status))
    client.remote.supports_comment_media.side_effect = error
    with pytest.raises(requests.HTTPError) as raised:
        run()
    assert raised.value is error
    assert calls == []
    client.remote.analyze_image.assert_not_called()


def test_media_prompt_budget_preserves_original_task_and_sends_no_request(setup):
    run, client, calls, _, config = setup
    config['prompt'] = 'rules' * 3000
    client.analyze_image = Mock()
    result = run()
    assert result['audit_status'] == 'failed' and result['reason'] == 'prompt_budget'
    assert calls == []
    client.analyze_image.assert_not_called()
