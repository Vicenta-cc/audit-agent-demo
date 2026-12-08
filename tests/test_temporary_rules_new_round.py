"""Temporary-rule creation must distinguish frozen rounds from editable drafts."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from backend.investigation_creation.configure import NAME
from backend.investigation_creation.contracts import ConfirmAndQueueCommand
from test_investigation_creation_conversation import creation_stack, _run_scripted_creation_turn
from test_ruleset_proposal_presentation import content
from test_investigation_rounds import rounds
from test_unified_draft_configuration import P, prepare, call
from test_upload_attachment_messages import upload

POST = 'https://www.douyin.com/video/7713537910259250825'


@pytest.mark.parametrize('new_rules', [False, True])
@pytest.mark.parametrize('confirmed,operation', [(False, 'create'), (True, 'create'), (False, 'update')])
def test_upload_temporary_rules_to_detail_new_round(rounds, content, new_rules, confirmed, operation):
    stack = rounds
    first, ctx, manager, rule, _, _ = prepare(stack, content)
    session = first['session_id']
    asset = upload(stack, session, 'first')
    accept = stack['conversation'].accept_message
    with patch.object(stack['conversation'], 'accept_message',
            side_effect=lambda *a, **kw: accept(*a, **kw, attachment_ids=[asset['id']])):
        created = _run_scripted_creation_turn(stack, session_id=session,
            client_message_id='upload', content='采用展示的规则审核附件，先准备草案',
            actions=[(NAME, dict(operation='create', scope_decision='none',
                title='上传审核', objective='审核附件', attachment_ids=[asset['id']], ruleset_ref=rule['resource_ref']))])
    draft = created['turn'].public_artifact['draft']
    app = stack['app_service']
    if confirmed:
        old_run = app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft['id'],
            expected_revision=1, confirmed=True, idempotency_key='old-round'), principal=P)
        frozen = deepcopy(old_run.confirmed_configuration)
    original = app.get_draft(draft['id'], principal=P)
    if new_rules:
        changed = deepcopy(content)
        changed['name'] += ' 新规则'
        _run_scripted_creation_turn(stack, session_id=session, client_message_id='new-rules',
            content='改用这份规则，先展示', actions=[('create_ruleset_proposal', {'content': changed})])
        with stack['creation_store']._connect() as db:
            proposal_id = db.execute('SELECT proposal_id FROM ruleset_proposals ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        rule = manager.get_edit(proposal_id, **ctx)
    quote = '沿用刚展示的规则，调查这条视频 ' + POST
    args = dict(operation='create', scope_decision='none', title='单帖审核', objective='审核新帖子',
        platform='dy', post_url=POST, post_source_quote=quote, ruleset_ref=rule['resource_ref'])
    if operation == 'update':
        args.pop('scope_decision')
        args.update(operation='update', draft_id=draft['id'], expected_revision=1)
    result, identity, _ = call(stack, session, args, 'new-round', message=quote)
    if not confirmed and operation == 'create':
        assert result['error']['code'] == 'DRAFT_TARGET_REQUIRED', result
        assert result['error']['details']['draft_id'] == draft['id']
        expected_count = 1
    else:
        assert result['status'] == 'ok', result
        new_draft = result['data']['draft']
        assert (new_draft['id'] != draft['id']) == confirmed
        assert new_draft['current_revision'] == (1 if confirmed else 2)
        assert new_draft['configuration']['investigation']['mode'] == 'detail'
        assert new_draft['configuration']['investigation']['post_url'] == POST
        assert new_draft['configuration']['judgement']['content']['name'] == content['name'] + (' 新规则' if new_rules else '')
        if confirmed:
            assert stack['creation_store'].get_run(old_run.id, principal=P.id).confirmed_configuration == frozen
        assert stack['tool_service'].execute_with_identity(NAME, args, principal=P, identity=identity) == result
        expected_count = 2 if confirmed else 1
    if operation == 'create':
        assert app.get_draft(draft['id'], principal=P) == original
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_drafts').fetchone()[0] == expected_count
        assert db.execute('SELECT COUNT(*) FROM ruleset_proposal_approvals').fetchone()[0] == (2 if confirmed or operation == 'update' else 1)
