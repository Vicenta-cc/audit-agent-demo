"""Real configure/store transitions; scripted calls do not measure AI accuracy."""
from copy import deepcopy
from itertools import permutations

import pytest

from backend.investigation_creation.contracts import ConfirmAndQueueCommand
from test_geographic_draft_configuration import setup_geo
from test_geographic_scope_intent import catalog
from test_investigation_creation_conversation import creation_stack, ScriptedCreationHermesAgent
from test_investigation_rounds import rounds
from test_ruleset_proposal_presentation import content
from test_unified_draft_configuration import P, call, prepare
from test_upload_attachment_messages import upload

MODES = ('search', 'creator', 'detail', 'upload')
POST = 'https://www.douyin.com/video/7713537910259250825'
CREATOR = 'https://www.douyin.com/user/MS4wLjABAAAA-valid'
QUOTE = '采用刚才规则。单帖来源选择这条视频 ' + POST


def selection(mode, word, asset):
    if mode == 'upload':
        return {'attachment_ids': [asset['id']]}
    source = {
        'search': {'lexicon_ref': word['resource_ref']},
        'creator': {'creator_url': CREATOR},
        'detail': {'post_url': POST, 'post_source_quote': QUOTE},
    }[mode]
    return {'platform': 'dy', **source}


def seed(stack, body, mode):
    first, _, _, rule, word, _ = prepare(stack, body, formal_rules=True, formal_lexicon=True)
    sid = first['session_id']
    asset = upload(stack, sid)
    turn, _ = stack['conversation'].accept_message(sid, principal=P,
        client_message_id='mode-selection', content=QUOTE, attachment_ids=[asset['id']])
    result, _, _ = call(stack, sid, dict(operation='create', scope_decision='none',
        title='来源切换', objective='调查招聘风险', ruleset_ref=rule['resource_ref'],
        **selection(mode, word, asset)), turn=turn)
    assert result['status'] == 'ok', result
    return sid, turn, word, asset, result['data']['draft'], rule


def assert_source(configuration, mode, asset):
    assert configuration.platform.value == ('local' if mode == 'upload' else 'dy')
    source = configuration.investigation.model_dump(mode='json')
    assert source['mode'] == mode
    expected_field = {'search': 'recall_plan', 'creator': 'creator_url',
                      'detail': 'post_url', 'upload': 'upload_manifest'}[mode]
    for field in ('recall_plan', 'creator_url', 'post_url', 'upload_manifest'):
        assert (field in source) == (field == expected_field), source
    if mode == 'upload':
        assert [item['id'] for item in source['upload_manifest']['assets']] == [asset['id']]
    elif mode == 'detail':
        assert source['post_url'] == POST
        assert source['target_source']['source_quote'] == QUOTE
    elif mode == 'creator':
        assert source['creator_url'] == CREATOR
    else:
        assert source['recall_plan']['strategy'] == 'existing_lexicon'


@pytest.mark.parametrize('before_mode,after_mode', tuple(permutations(MODES, 2)),
                         ids=lambda value: value)
def test_all_directed_source_changes_update_one_draft(creation_stack, content, before_mode, after_mode):
    stack = creation_stack
    sid, turn, word, asset, draft, _ = seed(stack, content, before_mode)
    original = stack['app_service'].get_draft(draft['id'], principal=P)
    result, _, _ = call(stack, sid, dict(operation='update', draft_id=draft['id'],
        expected_revision=1, **selection(after_mode, word, asset)), 'switch', turn=turn)
    assert result['status'] == 'ok', result
    updated = stack['app_service'].get_draft(draft['id'], principal=P)
    assert updated.id == original.id
    assert updated.current_revision == 2
    assert updated.title == original.title and updated.objective == original.objective
    assert updated.configuration.judgement == original.configuration.judgement
    assert updated.configuration.task_parameters == original.configuration.task_parameters
    assert_source(updated.configuration, after_mode, asset)
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_drafts').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM investigation_draft_revisions WHERE draft_id=?',
                          (original.id,)).fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 0
    assert stack['jobs'].list() == []


def test_switch_to_upload_clears_platform_geography_atomically(creation_stack, content, catalog):
    stack = creation_stack
    first, _, _, _, _, _, result, _ = setup_geo(stack, content, formal_rules=True)
    original = stack['app_service'].get_draft(result['data']['draft']['id'], principal=P)
    assert original.configuration.relevance_scope is not None
    assert original.configuration.relevance_scope_state is not None
    asset = upload(stack, first['session_id'])
    turn, _ = stack['conversation'].accept_message(first['session_id'], principal=P,
        client_message_id='switch-local', content='改为审核上传图片，规则沿用', attachment_ids=[asset['id']])
    result, _, _ = call(stack, first['session_id'], dict(operation='update', draft_id=original.id,
        expected_revision=1, attachment_ids=[asset['id']]), 'switch-local', turn=turn)
    assert result['status'] == 'ok', result
    updated = stack['app_service'].get_draft(original.id, principal=P)
    assert_source(updated.configuration, 'upload', asset)
    assert updated.current_revision == 2
    assert updated.configuration.relevance_scope is None
    assert updated.configuration.relevance_scope_state is None
    assert updated.configuration.judgement == original.configuration.judgement
    assert not any(item['code'].startswith('RELEVANCE_SCOPE')
                   for item in result['data']['confirmation_preview']['blockers'])


@pytest.mark.parametrize('failure', ['unsent_attachment', 'missing_platform', 'unquoted_post', 'stale_revision'])
def test_failed_source_switch_preserves_entire_draft(creation_stack, content, failure):
    stack = creation_stack
    initial = 'search' if failure == 'unsent_attachment' else 'upload'
    sid, turn, word, asset, draft, _ = seed(stack, content, initial)
    original = stack['app_service'].get_draft(draft['id'], principal=P)
    patch = selection('detail', word, asset)
    if failure == 'unsent_attachment':
        unsent = upload(stack, sid, 'unsent')
        patch = {'attachment_ids': [unsent['id']]}
    elif failure == 'missing_platform':
        patch.pop('platform')
    elif failure == 'unquoted_post':
        patch['post_source_quote'] = '不存在的用户原话 ' + POST
    args = dict(operation='update', draft_id=original.id, expected_revision=99 if failure == 'stale_revision' else 1,
                title='失败时不应写入', **patch)
    result, _, _ = call(stack, sid, args, 'invalid-switch', turn=turn)
    assert result['status'] == 'error', result
    if failure == 'missing_platform':
        assert result['error']['code'] == 'PLATFORM_REQUIRED'
    assert stack['app_service'].get_draft(original.id, principal=P) == original
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_draft_revisions WHERE draft_id=?',
                          (original.id,)).fetchone()[0] == 1


def test_confirmed_upload_cannot_be_replaced_in_place(creation_stack, content):
    stack = creation_stack
    sid, turn, word, asset, draft, _ = seed(stack, content, 'upload')
    app = stack['app_service']
    run = app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft['id'], expected_revision=1,
        confirmed=True, idempotency_key='freeze-upload'), principal=P)
    original = app.get_draft(draft['id'], principal=P)
    frozen = deepcopy(run.confirmed_configuration)
    result, _, _ = call(stack, sid, dict(operation='update', draft_id=draft['id'],
        expected_revision=1, **selection('detail', word, asset)), 'replace-confirmed', turn=turn)
    assert result['status'] == 'error', result
    assert app.get_draft(draft['id'], principal=P) == original
    assert app.store.get_run(run.id, principal=P.id).confirmed_configuration == frozen


@pytest.mark.parametrize('before_mode,after_mode', tuple(permutations(MODES, 2)), ids=lambda value: value)
def test_confirmed_sources_start_new_round_without_mutating_history(rounds, content, before_mode, after_mode):
    stack = rounds
    sid, turn, word, asset, first, rule = seed(stack, content, before_mode)
    app = stack['app_service']
    # Finish the real application turn without further scripted tool mutations,
    # so the next create gets a distinct durable creation-operation identity.
    conv = stack['conversation']
    conv._agents[sid] = ScriptedCreationHermesAgent(session_id=sid,
        tool_service=stack['tool_service'], principal_resolver=conv.principal_for_session,
        actions=[], final_response='配置已准备')
    conv.execute_turn(turn.id)
    assert conv.store.get_turn(turn.id).status == 'completed'
    run = app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=first['id'], expected_revision=1,
        confirmed=True, idempotency_key='first-round'), principal=P)
    frozen = deepcopy(run.confirmed_configuration)
    original = app.get_draft(first['id'], principal=P)
    next_turn, _ = conv.accept_message(sid, principal=P, client_message_id='new-round',
        content=QUOTE, attachment_ids=[asset['id']])
    result, identity, _ = call(stack, sid, dict(operation='create', scope_decision='none',
        title='第二轮来源', objective='调查招聘风险', ruleset_ref=rule['resource_ref'],
        **selection(after_mode, word, asset)), 'new-round', turn=next_turn)
    assert result['status'] == 'ok', result
    second = app.get_draft(result['data']['draft']['id'], principal=P)
    assert second.id != original.id and second.current_revision == 1
    assert_source(second.configuration, after_mode, asset)
    assert second.configuration.judgement == original.configuration.judgement
    assert app.get_draft(original.id, principal=P) == original
    assert app.store.get_run(run.id, principal=P.id).confirmed_configuration == frozen
    from backend.investigation_creation.rounds import draft_ids
    with app.store._connect() as db:
        assert draft_ids(db, sid, P.id) == [original.id, second.id]
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 1


@pytest.mark.parametrize('entry', ['api', 'store'])
def test_platform_to_upload_cannot_bind_another_chat(creation_stack, content, entry):
    from backend.investigation_creation.contracts import InvestigationDraftConfiguration
    from backend.investigation_creation.errors import PrincipalAccessDeniedError

    stack = creation_stack
    _, _, _, _, draft, _ = seed(stack, content, 'search')
    app = stack['app_service']
    original = app.get_draft(draft['id'], principal=P)
    other = stack['conversation'].create_session(principal=P)
    asset = upload(stack, other.id)
    stack['conversation'].accept_message(other.id, principal=P, client_message_id='other-files',
        content='审核上传图片', attachment_ids=[asset['id']])
    manifest = app.build_upload_manifest([asset['id']], principal=P, session_id=other.id)
    configuration = deepcopy(draft['configuration'])
    configuration['platform'] = 'local'
    configuration['investigation'] = {'mode': 'upload', 'upload_manifest': manifest.model_dump(mode='json')}
    if entry == 'api':
        response = stack['client'].patch(f"/api/investigation-drafts/{draft['id']}", json={
            'expected_revision': 1, 'configuration': configuration})
        assert response.status_code == 404, response.text
    else:
        with pytest.raises(PrincipalAccessDeniedError):
            app.store.update_draft(original.id, principal=P.id, expected_revision=1,
                configuration=InvestigationDraftConfiguration.model_validate(configuration))
    assert app.get_draft(original.id, principal=P) == original
