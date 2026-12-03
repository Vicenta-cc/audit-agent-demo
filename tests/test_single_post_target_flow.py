"""Real tool/store boundaries; scripted calls are not the live Agent evaluation."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from backend.investigation_creation.configure import NAME, ConfigureDraftInput
from backend.investigation_creation.contracts import ConfirmAndQueueCommand, UpdateDraftCommand
from backend.investigation_creation.errors import ConfigurationValidationError
from backend.investigation_creation.store import InvestigationCreationStore
from test_investigation_creation_conversation import creation_stack, _run_scripted_creation_turn
from test_ruleset_proposal_presentation import content, evidence
from test_unified_draft_configuration import P, prepare, call

A = 'https://www.douyin.com/video/7713537910259250825'
B = 'https://www.douyin.com/video/7713537910259250826'
SHORT = 'https://v.douyin.com/VdcX9bpXN-g/'


def turn(stack, session, text, args=None):
    return _run_scripted_creation_turn(stack, session_id=session, content=text,
        client_message_id=uuid4().hex, actions=[] if args is None else [(NAME, args)])


def setup(stack, content, formal=False):
    first, ctx, manager, rule, word, args = prepare(stack, content, formal_rules=formal)
    args.pop('lexicon_ref')
    args.update(platform='dy', post_url=A, post_source_quote='调查这条视频 ' + A)
    return first['session_id'], args


def saved(stack, draft_id):
    return stack['app_service'].get_draft(draft_id, principal=P)


@pytest.mark.parametrize('formal', [False, True])
def test_adopt_after_multiple_turns_preserves_target_through_confirmation(creation_stack, content, formal):
    stack = creation_stack
    session, args = setup(stack, content, formal)
    selected = turn(stack, session, args['post_source_quote'])
    turn(stack, session, '先解释一下规则的适用范围')
    result = turn(stack, session, '采用刚才展示的规则', args)
    draft = result['turn'].public_artifact['draft']
    original = saved(stack, draft['id'])
    assert original.configuration.investigation.mode == 'detail'
    assert original.configuration.investigation.post_url == A
    assert original.configuration.investigation.target_source.source_turn_id == selected['turn'].id
    assert 'target_source' not in json.dumps(draft)
    result = turn(stack, session, '仅修改标题', dict(operation='update', draft_id=draft['id'],
        expected_revision=1, title='修改后的标题'))
    assert saved(stack, draft['id']).configuration == original.configuration
    reopened = InvestigationCreationStore(stack['creation_store'].db_path)
    assert reopened.get_draft(draft['id'], principal=P.id).configuration == original.configuration
    run = stack['app_service'].confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft['id'],
        expected_revision=2, confirmed=True, idempotency_key='detail-confirm'), principal=P)
    assert run.confirmed_configuration['execution']['crawl_mode'] == 'detail'
    assert run.confirmed_configuration['execution']['post_url'] == A
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_runs').fetchone()[0] == 1


@pytest.mark.parametrize('formal', [False, True])
def test_latest_b_selected_after_a_and_stale_a_rejected(creation_stack, content, formal):
    stack = creation_stack
    session, args = setup(stack, content, formal)
    turn(stack, session, args['post_source_quote'])
    turn(stack, session, '改查这条视频 ' + B)
    failure, _, pending = call(stack, session, args, message='采用规则')
    assert failure['error']['code'] == 'POST_TARGET_SOURCE_SUPERSEDED', failure
    args.update(post_url=B, post_source_quote='改查这条视频 ' + B)
    success, _, _ = call(stack, session, args, call_id='use-latest', turn=pending)
    assert success['status'] == 'ok', success
    target = saved(stack, success['data']['draft']['id']).configuration.investigation
    assert target.post_url == B


@pytest.mark.parametrize('invalid', ['mismatch', 'missing_source', 'multiple', 'unsafe', 'stale_revision'])
def test_invalid_update_is_atomic(creation_stack, content, invalid):
    stack = creation_stack
    session, args = setup(stack, content)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    quote = '改查这条视频 ' + B
    changes = dict(operation='update', draft_id=before.id, expected_revision=1,
        title='不得写入', post_url=B, post_source_quote=quote)
    message = quote
    if invalid == 'mismatch':
        changes['post_url'] = A
    elif invalid == 'missing_source':
        changes['post_source_quote'] = '用户没有说过 ' + B
    elif invalid == 'multiple':
        message += ' 还有 ' + A
    elif invalid == 'unsafe':
        changes['post_url'] = changes['post_source_quote'] = message = 'https://127.0.0.1/video/123'
    else:
        changes['expected_revision'] = 99
    failure, _, _ = call(stack, session, changes, message=message)
    assert failure['status'] == 'error', failure
    assert saved(stack, before.id) == before


def test_new_target_cannot_be_ignored_by_title_only_update(creation_stack, content):
    stack = creation_stack
    session, args = setup(stack, content)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    turn(stack, session, '改查这个 ' + B)
    failure, _, _ = call(stack, session, dict(operation='update', draft_id=before.id,
        expected_revision=1, title='只改标题'), message='继续')
    assert failure['error']['code'] == 'POST_TARGET_SOURCE_SUPERSEDED', failure
    assert saved(stack, before.id) == before


def test_same_source_reuses_saved_canonical_url_even_if_shortlink_changes(creation_stack, content, monkeypatch):
    stack = creation_stack
    session, args = setup(stack, content)
    args.update(post_url=SHORT, post_source_quote='调查这条视频 ' + SHORT)
    requests = []
    monkeypatch.setattr('backend.audit_agent.creator_url._read_share_redirect',
        lambda *a, **kw: requests.append(a) or A)
    result = turn(stack, session, args['post_source_quote'], args)
    draft = result['turn'].public_artifact['draft']
    assert len(requests) == 1
    monkeypatch.setattr('backend.audit_agent.creator_url._read_share_redirect',
        lambda *a, **kw: pytest.fail('saved target must not resolve again'))
    turn(stack, session, '沿用原视频，改标题', dict(operation='update', draft_id=draft['id'],
        expected_revision=1, title='继续调查', post_url=SHORT, post_source_quote=args['post_source_quote']))
    assert saved(stack, draft['id']).configuration.investigation.post_url == A


def test_public_round_trip_cannot_forge_target_provenance(creation_stack, content):
    stack = creation_stack
    session, args = setup(stack, content, formal=True)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    public = deepcopy(result['turn'].public_artifact['draft']['configuration'])
    stack['app_service'].update_draft(UpdateDraftCommand(draft_id=before.id,
        expected_revision=1, title='API标题', configuration=public), principal=P)
    assert saved(stack, before.id).configuration.investigation == before.configuration.investigation
    public['investigation']['post_url'] = B
    with pytest.raises(ConfigurationValidationError, match='对话'):
        stack['app_service'].update_draft(UpdateDraftCommand(draft_id=before.id,
            expected_revision=2, configuration=public), principal=P)


def test_adopting_updated_temporary_rules_preserves_target(creation_stack, content):
    stack = creation_stack
    session, args = setup(stack, content)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    updated_rules = deepcopy(content)
    updated_rules['name'] = '第二版规则'
    _run_scripted_creation_turn(stack, session_id=session, content='修改规则标题',
        client_message_id='edit-rules', actions=[('update_ruleset_proposal', {
            'proposal_id': before.configuration.judgement.proposal_id,
            'expected_version': 1, 'content': updated_rules})])
    ref = stack['app_service'].resource_management.get_edit(
        before.configuration.judgement.proposal_id, session_id=session, principal=P)['resource_ref']
    example = '这是规则讨论的例子，调查仍然是原视频 ' + B
    turn(stack, session, example)
    turn(stack, session, '采用更新后的规则', dict(operation='update', draft_id=before.id,
        expected_revision=1, ruleset_ref=ref, post_keep_quote=example))
    after = saved(stack, before.id)
    assert after.configuration.judgement.proposal_version == 2
    assert after.configuration.investigation.post_url == A
    assert after.configuration.investigation.target_source.preservation.source_quote == example
    assert after.current_revision == 2


def test_previous_confirmed_round_cannot_supply_new_target(creation_stack, content):
    stack = creation_stack
    session, args = setup(stack, content, formal=True)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    # Fixture simulates a previously confirmed round; detail execution itself is
    # deliberately unavailable in this increment. Exercise the shared boundary.
    with stack['creation_store']._connect() as db:
        db.execute("UPDATE investigation_drafts SET status='QUEUED', confirmed_at=?, confirmed_revision=1 WHERE id=?",
            (result['turn'].completed_at, before.id))
    failure, _, _ = call(stack, session, args, message='再建一次新调查')
    assert failure['error']['code'] == 'POST_TARGET_SOURCE_INVALID', failure


def test_configure_requires_exactly_one_target_and_source():
    base = dict(operation='create', scope_decision='none', title='t', objective='o', platform='dy',
        ruleset_ref='resource-ref:' + 'a' * 32, post_url=A, post_source_quote='调查 ' + A)
    ConfigureDraftInput(**base)
    for patch in [dict(creator_url='https://www.douyin.com/user/example'),
                  dict(lexicon_ref='resource-ref:' + 'b' * 32), dict(post_source_quote=None)]:
        with pytest.raises(ValueError):
            ConfigureDraftInput(**(base | patch))


@pytest.mark.parametrize('formal', [False, True])
@pytest.mark.parametrize('link', [B, 'https://example.com/rules'])
def test_example_and_linkless_clarification_preserve_saved_target(creation_stack, content, formal, link, monkeypatch):
    stack = creation_stack
    session, args = setup(stack, content, formal)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    example = '这个链接只是讨论规则的例子，调查目标不变：' + link
    turn(stack, session, example)
    # The Agent explicitly identifies a preservation statement. No target URL
    # is supplied or resolved, and the backend can only retain the saved one.
    monkeypatch.setattr('backend.investigation_creation.post_target.resolve_post_url',
        lambda *a, **kw: pytest.fail('keeping a verified target must not resolve it'))
    result = turn(stack, session, '只把标题改为保留目标', dict(operation='update',
        draft_id=before.id, expected_revision=1, title='保留目标', post_keep_quote=example))
    after = saved(stack, before.id)
    assert after.title == '保留目标'
    assert after.configuration.investigation.post_url == A
    assert after.configuration.investigation.target_source.source_user_message_id == before.configuration.investigation.target_source.source_user_message_id
    assert 'target_source' not in json.dumps(result['turn'].public_artifact['draft'])
    turn(stack, session, '再看看这个例子 ' + B)
    clarification = '刚才只是例子，仍调查原来的视频，标题改成继续原目标'
    turn(stack, session, clarification, dict(operation='update', draft_id=before.id,
        expected_revision=2, title='继续原目标', post_keep_quote=clarification))
    turn(stack, session, '仅修改标题', dict(operation='update', draft_id=before.id,
        expected_revision=3, title='完成澄清'))
    assert saved(stack, before.id).configuration.investigation.post_url == A
    assert saved(stack, before.id).current_revision == 4


@pytest.mark.parametrize('formal', [False, True])
def test_preservation_quote_cannot_override_later_switch(creation_stack, content, formal):
    stack = creation_stack
    session, args = setup(stack, content, formal)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    keep = '这个只是例子，仍查原视频 ' + B
    turn(stack, session, keep)
    switch = '现在明确改查这个视频 ' + B
    turn(stack, session, switch)
    patch = dict(operation='update', draft_id=before.id, expected_revision=1,
        title='不得写入', post_keep_quote=keep)
    failure, _, pending = call(stack, session, patch, message='采用', call_id='keep-before-switch')
    assert failure['error']['code'] == 'POST_TARGET_SOURCE_SUPERSEDED'
    assert saved(stack, before.id) == before
    result, _, _ = call(stack, session, dict(operation='update',
        draft_id=before.id, expected_revision=1, post_url=B, post_source_quote=switch),
        turn=pending, call_id='save-latest-target')
    assert result['status'] == 'ok', result
    after = saved(stack, before.id)
    failure, _, _ = call(stack, session, dict(patch, expected_revision=2),
        turn=pending, call_id='old-keep-after-switch')
    assert failure['error']['code'] == 'POST_TARGET_SOURCE_SUPERSEDED'
    assert saved(stack, before.id) == after
    result, _, _ = call(stack, session, dict(operation='update', draft_id=before.id,
        expected_revision=2, title='保留B'), turn=pending, call_id='title-after-switch')
    assert result['status'] == 'ok', result
    assert saved(stack, before.id).configuration.investigation.post_url == B


@pytest.mark.parametrize('invalid', ['invented', 'substring', 'search', 'search_adoption', 'new_target'])
def test_keep_target_requires_real_complete_quote_and_existing_detail(creation_stack, content, invalid):
    stack = creation_stack
    if invalid in ('search', 'search_adoption'):
        first, _, _, _, _, args = prepare(stack, content, formal_rules=True)
        session = first['session_id']
    else:
        session, args = setup(stack, content, formal=True)
    result = turn(stack, session, '调查这条视频 ' + A, args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    message = '仍查原视频，下面只是例子 ' + B
    quote = '仍查原视频' if invalid == 'substring' else message
    if invalid == 'invented':
        quote = '用户没有说过的保留目标原话'
    patch = dict(operation='update', draft_id=before.id, expected_revision=1,
        title='不得写入', post_keep_quote=quote)
    if invalid == 'new_target':
        patch.update(post_url=B, post_source_quote=message)
    if invalid == 'search_adoption':
        updated_rules = deepcopy(content)
        updated_rules['name'] = '更新审核规则'
        shown = _run_scripted_creation_turn(stack, session_id=session, content='生成新规则看看',
            client_message_id='new-rules', actions=[('create_ruleset_proposal', {'content': updated_rules})])
        proposal_id = evidence(shown)['proposal_id']
        patch['ruleset_ref'] = stack['app_service'].resource_management.get_edit(
            proposal_id, session_id=session, principal=P)['resource_ref']
    failure, _, _ = call(stack, session, patch, message=message)
    assert failure['status'] == 'error', failure
    assert saved(stack, before.id) == before


def test_keep_only_update_and_old_selection_cannot_erase_preservation(creation_stack, content):
    stack = creation_stack
    session, args = setup(stack, content, formal=True)
    result = turn(stack, session, args['post_source_quote'], args)
    before = saved(stack, result['turn'].public_artifact['draft']['id'])
    quote = '这个只是例子，不改调查目标 ' + B
    turn(stack, session, quote, dict(operation='update', draft_id=before.id,
        expected_revision=1, post_keep_quote=quote))
    kept = saved(stack, before.id)
    reopened = InvestigationCreationStore(stack['creation_store'].db_path)
    assert reopened.get_draft(before.id, principal=P.id).configuration == kept.configuration
    failure, _, _ = call(stack, session, dict(operation='update', draft_id=before.id,
        expected_revision=2, post_url=A, post_source_quote=args['post_source_quote']), message='继续')
    assert failure['error']['code'] == 'POST_TARGET_SOURCE_SUPERSEDED'
    assert saved(stack, before.id) == kept


def test_keep_quote_cannot_create_a_draft():
    with pytest.raises(ValueError, match='post_keep_quote'):
        ConfigureDraftInput(operation='create', scope_decision='none', title='t', objective='o',
            platform='dy', ruleset_ref='resource-ref:' + 'a' * 32,
            post_url=A, post_source_quote='调查 ' + A, post_keep_quote='仍查原视频')


def test_checkpoint_answer_displays_saved_video_without_keyword_scope():
    from backend.investigation_creation.conversation import InvestigationCreationConversationService
    answer = InvestigationCreationConversationService._checkpoint_completion_answer({
        'draft': {'title': '单帖', 'configuration': {'investigation': {'mode': 'detail', 'post_url': A}}},
        'confirmation_preview': {'mode': 'detail', 'platform': 'dy', 'max_notes': 1,
            'blockers': [{'message': '单帖执行尚未接通'}]},
    })
    assert A in answer
    assert '1 条指定视频' in answer
    assert '每关键词' not in answer
    assert '尚未开始采集' in answer
