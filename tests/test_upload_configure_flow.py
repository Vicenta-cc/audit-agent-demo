"""Uploaded sources use the actual existing configure and resource adoption tool."""
from copy import deepcopy
import pytest

from backend.investigation_creation.configure import ConfigureDraftInput
from backend.investigation_creation.contracts import CollectionConfiguration, QueryInvestigationOptions
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_unified_draft_configuration import prepare, call, P
from test_upload_attachment_messages import upload


@pytest.mark.parametrize('formal', [True, False])
def test_configure_upload_create_append_remove_and_preserve_resources(creation_stack, content, formal):
    stack = creation_stack
    first, ctx, manager, rule, _, _ = prepare(stack, content, formal_rules=formal)
    session = first['session_id']
    files = [upload(stack, session, str(i)) for i in range(3)]
    turn, _ = stack['conversation'].accept_message(session, principal=P,
        client_message_id='files', content='采用刚才的审核规则，审核这些文件并创建草案',
        attachment_ids=[f['id'] for f in files])
    args = dict(operation='create', scope_decision='none', title='上传素材', objective='审核招聘风险',
                ruleset_ref=rule['resource_ref'], attachment_ids=[f['id'] for f in files[:2]])
    result, identity, _ = call(stack, session, args, turn=turn)
    assert result['status'] == 'ok', result
    draft = result['data']['draft']
    assert draft['configuration']['platform'] == 'local'
    assert draft['configuration']['judgement']['strategy'] == ('existing_ruleset' if formal else 'temporary_ruleset')
    saved = deepcopy(draft['configuration']['judgement'])
    for revision, selection in [(1, files), (2, files[1:])]:
        result, _, _ = call(stack, session, dict(operation='update', draft_id=draft['id'],
            expected_revision=revision, attachment_ids=[f['id'] for f in selection]), f'change-{revision}', turn=turn)
        assert result['status'] == 'ok', result
        updated = result['data']['draft']
        assert updated['configuration']['judgement'] == saved
        assert updated['objective'] == '审核招聘风险'
        assert [a['id'] for a in updated['configuration']['investigation']['upload_manifest']['assets']] == [f['id'] for f in selection]
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 0
    assert stack['jobs'].list() == []


@pytest.mark.parametrize('patch', [
    {'attachment_ids': []}, {'attachment_ids': ['../file']},
    {'attachment_ids': ['attachment:' + 'a'*32]*2},
    {'platform': 'dy'}, {'scope_decision': 'apply'}, {'creator_url': 'https://example.com/user'},
])
def test_upload_tool_rejects_ambiguous_or_invalid_sources(patch):
    args = dict(operation='create', scope_decision='none', title='素材', objective='审核',
                ruleset_ref='resource-ref:'+'b'*32, attachment_ids=['attachment:'+'a'*32])
    with pytest.raises(ValueError):
        ConfigureDraftInput.model_validate(args | patch)


def test_old_platform_collection_limit_remains_enforced():
    with pytest.raises(ValueError):
        CollectionConfiguration(crawl_mode='search', keywords=['risk'], max_notes=31)
    assert QueryInvestigationOptions(mode='upload').mode == 'upload'


def test_attachment_context_omits_old_round_catalog_but_preserves_copied_selection():
    from types import SimpleNamespace
    from backend.investigation_creation.conversation import InvestigationCreationConversationService
    old = {'id': 'attachment:'+'a'*32, 'filename': 'old.png', 'media_type': 'image', 'sha256': 'secret-metadata'}
    copied = {'id': 'attachment:'+'b'*32, 'filename': 'copied.png', 'media_type': 'image'}
    new = {'id': 'attachment:'+'c'*32, 'filename': 'new.png', 'media_type': 'image'}
    workspace = SimpleNamespace(run=None, rounds=({'run': {'created_at': '2026-12-04T10:00:00'}},),
        draft_artifact={'draft': {'configuration': {'investigation': {'mode': 'upload', 'upload_manifest': {'assets': [copied]}}}}},
        messages=[SimpleNamespace(id='old', role='user', created_at='2026-12-04T09:00:00', content='旧材料', metadata={'attachments': [old]}),
                  SimpleNamespace(id='new', role='user', created_at='2026-12-04T11:00:00', content='新增供参考', metadata={'attachments': [new]})])
    context = InvestigationCreationConversationService._attachment_context(workspace)
    assert old['id'] not in context and 'secret-metadata' not in context
    assert copied['id'] in context and new['id'] in context and '新增供参考' in context
