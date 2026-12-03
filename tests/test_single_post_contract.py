"""Detail configuration uses the shared preview and confirmation contract."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.investigation_creation.contracts import (
    DetailInvestigationMode, InvestigationDraft, InvestigationDraftConfiguration,
    InvestigationTaskParameters, QueryInvestigationOptions,
)
from backend.investigation_creation.errors import ConfigurationValidationError
from backend.investigation_creation.public_projection import draft_artifact, public_configuration
from backend.investigation_creation.resources import planned_contents
from backend.rulesets.compiler import content_hash
from backend.rulesets.contracts import RuleSetContent
from test_investigation_draft_configuration_m3 import m3_stack, _principal, _judgement, _ruleset, _temporary_configuration

A = 'https://www.douyin.com/video/7713537910259250825'


def detail_configuration(stack, *, temporary=False):
    judgement = _judgement(_ruleset(stack))
    if temporary:
        content = RuleSetContent.model_validate(json.loads(
            (Path(__file__).parent / 'fixtures/recruitment_fraud_ruleset.json').read_text()))
        judgement = dict(strategy='temporary_ruleset', proposal_id='fixture-proposal',
            proposal_version=1, content_hash=content_hash(content), content=content)
    return InvestigationDraftConfiguration(platform='dy',
        investigation=dict(mode='detail', post_url=A), judgement=judgement)


def resource_draft(configuration, principal):
    # Resource-level fixture: source-authorized creation is tested at the tool boundary.
    return InvestigationDraft(id='fixture-draft', owner_principal=principal.id,
        status='DRAFT', current_revision=1, title='调查这条视频', objective='审核作品与本轮评论',
        configuration=configuration, created_by=principal.id, updated_by=principal.id,
        created_at='2026-12-02T00:00:00Z', updated_at='2026-12-02T00:00:00Z')


@pytest.mark.parametrize('temporary', [False, True])
def test_detail_preview_keeps_target_and_allows_confirmation(m3_stack, temporary):
    from crawler_auth_fixtures import mark_camoufox_login_verified
    accounts = m3_stack['crawler_accounts']
    for account in accounts.list(platform='dy'):
        mark_camoufox_login_verified(accounts, account['id'])
    principal = _principal(m3_stack)
    configuration = detail_configuration(m3_stack, temporary=temporary)
    resources = m3_stack['resources']
    resolved = resources.resolve_authoritative_draft(configuration, principal=principal, resource_connection=None)
    assert resolved.normalized_configuration.investigation.post_url == A
    assert resolved.recall_lexicon is None
    draft = resource_draft(configuration, principal)
    preview = resources.confirmation_preview(draft, principal=principal)
    assert preview.mode == 'detail'
    assert preview.post_url == A
    assert preview.creator_url == ''
    assert preview.resolved_search_terms == []
    assert preview.recall_plan.strategy == 'none'
    assert preview.estimated_max_contents == preview.max_notes == 1
    assert preview.can_confirm, preview.blockers
    resolution = resources.resolve_confirmation(draft, principal=principal)
    assert resolution.execution.crawl_mode == 'detail'
    assert resolution.execution.post_url == A
    options = m3_stack['service'].query_investigation_options(
        QueryInvestigationOptions(mode='detail', platform='dy'), principal=principal)
    artifact = draft_artifact(SimpleNamespace(draft=draft, confirmation_preview=preview), options=options)
    assert artifact.suggestion.mode == 'detail'
    assert artifact.suggestion.post_url == A
    assert artifact.suggestion.search_terms == []
    assert not any(b.code == 'NO_PUBLISHED_RECALL_LEXICON' for b in options.blockers)


def test_detail_discriminant_rejects_search_and_creator_fields():
    for extra in ({'creator_url': 'https://www.douyin.com/user/abc'},
                  {'recall_plan': {'strategy': 'temporary_terms', 'terms': ['A']}}):
        with pytest.raises(ValidationError):
            DetailInvestigationMode.model_validate(dict(mode='detail', post_url=A, **extra))


@pytest.mark.parametrize('platform,url', [
    ('xhs', A), ('dy', 'https://www.douyin.com/user/abc'),
    ('dy', 'https://www.douyin.com/note/7713537910259250825'),
])
def test_invalid_detail_is_rejected_by_authoritative_resources(m3_stack, platform, url):
    configuration = detail_configuration(m3_stack).model_dump(mode='json')
    configuration['platform'] = platform
    configuration['investigation']['post_url'] = url
    with pytest.raises(ConfigurationValidationError) as error:
        m3_stack['resources'].resolve_authoritative_draft(
            InvestigationDraftConfiguration.model_validate(configuration),
            principal=_principal(m3_stack), resource_connection=None)
    assert error.value.code == 'INVALID_POST_URL'


def test_old_search_shape_and_capacity_remain_unchanged(m3_stack):
    configuration = InvestigationDraftConfiguration.model_validate(_temporary_configuration(m3_stack, ['A']))
    payload = configuration.model_dump(mode='json')
    assert 'post_url' not in payload['investigation']
    assert 'target_source' not in payload['investigation']
    assert public_configuration(configuration) == payload
    params = InvestigationTaskParameters(max_notes=2, max_total_notes=10)
    assert planned_contents(params, 'search', ['A', 'B']) == 4
    assert planned_contents(params, 'creator', []) == 10
    assert planned_contents(params, 'detail', []) == 1
    preview = m3_stack['resources'].confirmation_preview(resource_draft(configuration, _principal(m3_stack)), principal=_principal(m3_stack))
    assert 'post_url' not in preview.model_dump(mode='json')


def test_public_detail_omits_private_source_without_mutating_saved_payload(m3_stack):
    payload = detail_configuration(m3_stack).model_dump(mode='json')
    payload['investigation']['target_source'] = dict(principal='private-owner', session_id='private-session',
        source_turn_id='private-turn', source_user_message_id='private-message', source_sequence=1,
        source_quote='调查这个视频 ' + A, original_url=A)
    model = InvestigationDraftConfiguration.model_validate(payload)
    for value in (payload, model):
        public = public_configuration(value)
        assert public['investigation'] == {'mode': 'detail', 'post_url': A}
    assert payload['investigation']['target_source']['principal'] == 'private-owner'
    assert model.investigation.target_source.principal == 'private-owner'
