"""Uploaded sources reuse rule resolution and frozen cards without crawler limits."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.audit_agent.crawler_adapter import SUPPORTED_PLATFORMS
from backend.investigation_creation.contracts import (
    ConfirmationResolution, ConfirmedConfigurationSnapshotV4,
    InvestigationDraft, InvestigationDraftConfiguration, InvestigationTaskParameters,
    QueryInvestigationOptions, ResolvedExecutionConfiguration,
)
from backend.investigation_creation.errors import ConfigurationValidationError, ResourceStaleError
from backend.investigation_creation.frozen_preview import confirmed_run_preview
from backend.investigation_creation.principal import Principal
from backend.investigation_creation.public_projection import draft_artifact
from test_investigation_creation_conversation import creation_stack, _t1_temporary_arguments
from test_ruleset_proposal_presentation import content
from test_temporary_ruleset_execution import bound

P = Principal('principal-a')


def manifest(count=31):
    return {'session_id': 'session-upload', 'assets': [
        {'id': f'attachment:{i:032x}', 'filename': 'same-name.png' if i % 2 else 'same-name.mp4',
         'media_type': 'image' if i % 2 else 'video',
         'content_type': 'image/png' if i % 2 else 'video/mp4',
         'size': 100, 'sha256': 'a' * 64}
        for i in range(1, count + 1)
    ]}


def upload_draft(stack, *, judgement=None, count=31):
    arguments = _t1_temporary_arguments(stack)
    config = arguments['configuration']
    config['platform'] = 'local'
    config['investigation'] = {'mode': 'upload', 'upload_manifest': manifest(count)}
    if judgement is not None:
        config['judgement'] = judgement.model_dump(mode='json')
    return InvestigationDraft(
        id='draft-upload', owner_principal=P.id, status='DRAFT', current_revision=1,
        title='上传材料审核', objective='按所选规则审核全部文件',
        configuration=InvestigationDraftConfiguration.model_validate(config),
        created_by=P.id, updated_by=P.id, created_at='2026-12-04', updated_at='2026-12-04',
    )


def freeze(draft, resolution):
    snapshot = ConfirmedConfigurationSnapshotV4(
        **resolution.model_dump(mode='json'), schema_version='investigation-run-config-v4',
        draft_id=draft.id, draft_revision=draft.current_revision, title=draft.title,
        objective=draft.objective, max_notes=resolution.execution.max_notes,
        confirmed_by=P.id, confirmed_at='2026-12-04',
    )
    return SimpleNamespace(draft_id=draft.id, draft_revision=draft.current_revision,
                           confirmed_configuration=snapshot.model_dump(mode='json'))


def test_formal_upload_resolves_all_files_without_collection_resources(creation_stack):
    stack = creation_stack
    resources = stack['app_service'].resource_service
    draft = upload_draft(stack)
    resources.task_settings.save(InvestigationTaskParameters(
        max_notes=1, max_total_notes=2, analyze_limit=1, analysis_batch_size=3,
        collect_comments=True, max_comments=99, get_sub_comment=True, collect_media=False,
    ), 0)
    with patch.object(resources, '_available_crawler_accounts', side_effect=AssertionError('no crawler lookup')), \
         patch.object(resources.lexicon_store, 'get_category', side_effect=AssertionError('no lexicon lookup')), \
         patch.object(resources.crawler_account_store, 'get', side_effect=AssertionError('no account lookup')):
        preview = resources.confirmation_preview(draft, principal=P)
        resolution = resources.resolve_confirmation(draft, principal=P)
    assert preview.can_confirm and not preview.blockers
    assert preview.max_notes == preview.estimated_max_contents == preview.max_posts_per_keyword == 31
    assert preview.max_post_limit is None and preview.effective_parameters is None
    assert preview.max_comments_per_post == 0 and not preview.get_sub_comment
    assert preview.upload_manifest.model_dump(mode='json') == manifest()
    execution = resolution.execution
    assert execution.max_notes == execution.max_total_notes == execution.analyze_limit == 31
    # Reuse the existing effective settings, whose batch size is fixed at five.
    assert execution.analysis_batch_size == 5
    assert not execution.run_crawler and execution.source_output_id is None
    assert execution.crawler_account_id is None and execution.crawler_account_confirmed_state is None
    assert execution.collect_comments is False and execution.collect_media is True
    assert execution.max_comments == 0 and not execution.get_sub_comment
    assert execution.library_ids == [] and resolution.recall_plan is None
    assert execution.geographic_plan is None
    compiled = resources.ruleset_service.compile_for_execution(resolution.ruleset_revision.id, principal=P)
    assert execution.rule_snapshot == compiled['rule_snapshot']
    assert execution.audit_config_revision.config_hash == compiled['config_hash']
    assert 'local' not in SUPPORTED_PLATFORMS


def test_uploaded_frozen_preview_uses_manifest_after_live_settings_change(creation_stack):
    stack = creation_stack
    resources = stack['app_service'].resource_service
    draft = upload_draft(stack)
    resolution = resources.resolve_confirmation(draft, principal=P)
    run = freeze(draft, resolution)
    before = deepcopy(run.confirmed_configuration)
    resources.task_settings.save(InvestigationTaskParameters(max_notes=1, max_total_notes=1), 0)
    with patch.object(resources, 'resolve_confirmation', side_effect=AssertionError('no live resolution')), \
         patch.object(resources.task_settings, 'get', side_effect=AssertionError('no live settings')):
        preview = confirmed_run_preview(run)
    assert preview.upload_manifest.model_dump(mode='json') == manifest()
    assert preview.max_notes == preview.estimated_max_contents == 31
    assert preview.effective_parameters is None and preview.max_post_limit is None
    assert not preview.can_confirm and not preview.blockers
    assert run.confirmed_configuration == before


def test_temporary_upload_reuses_adopted_compiled_rule_source(creation_stack, content):
    stack = creation_stack
    adopted = bound(stack, content)
    draft = upload_draft(stack, judgement=adopted.configuration.judgement)
    resources = stack['app_service'].resource_service
    with patch.object(resources.ruleset_service, 'get_published', side_effect=AssertionError('no formal lookup')):
        preview = resources.confirmation_preview(draft, principal=P)
        resolution = resources.resolve_confirmation(draft, principal=P)
        frozen = confirmed_run_preview(freeze(draft, resolution))
    assert preview.can_confirm and preview.temporary_ruleset == adopted.configuration.judgement
    assert frozen.temporary_ruleset == adopted.configuration.judgement
    assert resolution.ruleset_revision is None
    assert 'temporary_ruleset' in resolution.execution.rule_snapshot
    assert 'ruleset_ref' not in resolution.execution.rule_snapshot


@pytest.mark.parametrize('failure', ['stale', 'missing', 'compiler'])
def test_upload_keeps_formal_resource_rejections(creation_stack, failure):
    stack = creation_stack
    resources = stack['app_service'].resource_service
    draft = upload_draft(stack)
    if failure == 'stale':
        config = draft.configuration.model_dump(mode='json')
        config['judgement']['expected_ruleset_content_hash'] = '0' * 64
        draft = draft.model_copy(update={'configuration': InvestigationDraftConfiguration.model_validate(config)})
        context = patch.object(resources, '_available_crawler_accounts', side_effect=AssertionError('no collection'))
    else:
        method = 'get_published' if failure == 'missing' else 'compile_for_execution'
        context = patch.object(resources.ruleset_service, method, side_effect=ValueError('invalid resource'))
    with context:
        preview = resources.confirmation_preview(draft, principal=P)
        assert not preview.can_confirm and preview.blockers
        with pytest.raises((ConfigurationValidationError, ResourceStaleError)):
            resources.resolve_confirmation(draft, principal=P)


def test_upload_resource_options_and_public_artifact_keep_same_rule_catalog(creation_stack):
    stack = creation_stack
    resources = stack['app_service'].resource_service
    draft = upload_draft(stack)
    options = resources.query_options(QueryInvestigationOptions(mode='upload', platform='local'), principal=P)
    assert [(item.id.value, item.available) for item in options.platforms] == [('local', True)]
    assert not options.recall_lexicons and options.ruleset_revisions
    artifact = draft_artifact(SimpleNamespace(draft=draft,
        confirmation_preview=resources.confirmation_preview(draft, principal=P)), options=options)
    public = artifact.model_dump(mode='json')
    assert public['suggestion']['mode'] == 'upload'
    assert public['confirmation_preview']['upload_manifest'] == manifest()
    assert public['draft']['configuration']['investigation']['upload_manifest'] == manifest()
    assert 'owner_principal' not in public['draft']


def test_upload_hash_binds_file_identity_metadata_and_order(creation_stack):
    resources = creation_stack['app_service'].resource_service
    draft = upload_draft(creation_stack)
    first = resources.resolve_confirmation(draft, principal=P)
    changed = draft.model_copy(deep=True)
    changed.configuration.investigation.upload_manifest.assets.reverse()
    assert resources.resolve_confirmation(changed, principal=P).config_hash != first.config_hash
    reordered_hash = resources.resolve_confirmation(changed, principal=P).config_hash
    config = changed.configuration.model_dump(mode='json')
    config['investigation']['upload_manifest']['assets'][0]['filename'] = 'renamed.mp4'
    changed = changed.model_copy(update={'configuration': InvestigationDraftConfiguration.model_validate(config)})
    assert resources.resolve_confirmation(changed, principal=P).config_hash != reordered_hash
    corrupt = first.model_dump(mode='json')
    corrupt['execution']['upload_manifest']['assets'][0]['sha256'] = 'b' * 64
    with pytest.raises(ValidationError, match='config_hash'):
        ConfirmationResolution.model_validate(corrupt)
    corrupt = first.execution.model_dump(mode='json')
    corrupt['max_notes'] = 30
    with pytest.raises(ValidationError):
        ResolvedExecutionConfiguration.model_validate(corrupt)
