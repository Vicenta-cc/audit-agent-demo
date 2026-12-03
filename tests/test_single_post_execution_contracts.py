"""Frozen single-post contracts; production execution remains separately blocked."""
import pytest
from pydantic import ValidationError

from backend.investigation_creation.contracts import (
    CollectionConfiguration, ConfirmationResolution, ConfirmationResolutionV3,
    ConfirmedConfigurationSnapshot, ConfirmedConfigurationSnapshotV3,
    ConfirmedConfigurationSnapshotV4, InvestigationConfiguration,
    LegacyInvestigationDraftConfigurationV3, ResolvedExecutionConfiguration,
    confirmed_configuration_hash,
)

A = 'https://www.douyin.com/video/7713537910259250825'
B = 'https://www.douyin.com/video/7713537910259250826'
CREATOR = 'https://www.douyin.com/user/creator123'
RULESET = dict(id='revision', ruleset_id='ruleset', name='Rules', domain='test',
               version=1, content_hash='a' * 64, enabled_rule_count=1, available=True)
POLICY = dict(id='policy', name='Policy', description='', published_version='1',
              published_config_hash='a' * 64, ruleset_revision_id='revision',
              ruleset_version=1, ruleset_content_hash='a' * 64, domain='test', available=True)


def execution_payload(mode='detail'):
    payload = dict(platform='dy', display_name='', crawl_mode=mode, keyword='',
        keyword_source='keyword', lexicon_category='', library_ids=['soft'], capabilities=[],
        scoring_template='balanced', rule_snapshot={}, lexicon_keywords=[],
        creator_url='', creator_id='', start_page=1, max_notes=1, max_comments=3,
        max_concurrency=1, max_items_per_minute=1, crawler_account_id=None,
        crawler_account_display_name='', crawler_account_confirmed_state=None,
        get_sub_comment=False, analyze_limit=1, run_crawler=True, source_output_id=None,
        analysis_batch_size=1, prompt_profile_snapshot={}, policy_id='',
        audit_config_revision=dict(source_policy_id='', source_policy_name='Policy',
            source_policy_version='', audit_config={}, knowledge_package_snapshots=[],
            rule_snapshot={}, prompt_profile_snapshot={}, config_hash='fixture'))
    if mode == 'detail':
        payload.update(post_url=A, max_total_notes=1)
    elif mode == 'creator':
        payload.update(creator_url=CREATOR, creator_id=CREATOR)
    else:
        payload.update(keyword='topic', lexicon_keywords=['topic'])
    return payload


def resolution_payload(mode='detail'):
    payload = dict(mode=mode, platform='dy', resolved_search_terms=[], creator_url='',
        recall_plan=None, ruleset_revision=RULESET.copy(), execution=execution_payload(mode))
    if mode == 'creator':
        payload['creator_url'] = CREATOR
    elif mode == 'search':
        payload['resolved_search_terms'] = ['topic']
        payload['recall_plan'] = dict(strategy='temporary_terms', lexicon_id='',
            runtime_content_hash='', enabled_main_terms=[], temporary_terms=['topic'],
            source_lexicon_ids=[])
    payload['config_hash'] = confirmed_configuration_hash(payload)
    return payload


def snapshot_payload(mode='detail'):
    return dict(**resolution_payload(mode), schema_version='investigation-run-config-v4',
        draft_id='draft', draft_revision=1, title='Title', objective='Objective',
        max_notes=1, confirmed_by='owner', confirmed_at='2026-12-03T00:00:00Z')


def test_detail_collection_and_execution_round_trip_without_network(monkeypatch):
    import backend.audit_agent.creator_url as urls
    monkeypatch.setattr(urls, 'resolve_post_url', lambda *a, **kw: pytest.fail('network resolver called'))
    collection = dict(crawl_mode='detail', post_url=A, max_notes=1, max_total_notes=1)
    parsed = InvestigationConfiguration(platform='dy', collection=collection)
    assert parsed.collection.model_dump(mode='json')['post_url'] == A
    assert CollectionConfiguration.model_validate(parsed.collection.model_dump()) == parsed.collection
    raw = execution_payload()
    assert ResolvedExecutionConfiguration.model_validate(raw).model_dump(mode='json') == raw
    snapshot = ConfirmedConfigurationSnapshotV4.model_validate(snapshot_payload())
    assert snapshot.execution.post_url == A
    assert 'post_url' not in snapshot.model_dump(mode='json')


@pytest.mark.parametrize('changes', [
    {'post_url': None}, {'post_url': ''}, {'post_url': 'https://v.douyin.com/abc/'},
    {'post_url': A + '?foo=bar'}, {'post_url': A + '/'},
    {'post_url': 'https://www.douyin.com/user/abc'},
    {'post_url': 'https://www.douyin.com/note/7713537910259250825'},
    {'keywords': ['topic']}, {'creator_url': CREATOR}, {'keyword_source': 'lexicon'},
    {'max_notes': 2}, {'max_total_notes': 2},
])
def test_detail_collection_rejects_invalid_targets_and_search_inputs(changes):
    with pytest.raises(ValidationError):
        CollectionConfiguration.model_validate(dict(crawl_mode='detail', post_url=A,
            max_notes=1, max_total_notes=1) | changes)


def test_detail_collection_rejects_other_platform():
    with pytest.raises(ValidationError):
        InvestigationConfiguration(platform='xhs', collection=dict(crawl_mode='detail',
            post_url=A, max_notes=1, max_total_notes=1))


@pytest.mark.parametrize('changes', [
    {'platform': 'xhs'}, {'post_url': None}, {'post_url': A + '?foo=bar'},
    {'post_url': 'https://v.douyin.com/abc/'}, {'post_url': CREATOR},
    {'keyword': 'topic'}, {'lexicon_keywords': ['topic']}, {'lexicon_category': 'lexicon'},
    {'keyword_source': 'lexicon'}, {'creator_url': CREATOR}, {'creator_id': 'creator123'},
    {'geographic_plan': {}}, {'max_notes': 2}, {'max_total_notes': None},
    {'max_total_notes': 2}, {'analyze_limit': 0}, {'analyze_limit': 2},
])
def test_detail_execution_rejects_invalid_frozen_inputs(changes):
    with pytest.raises(ValidationError):
        ResolvedExecutionConfiguration.model_validate(execution_payload() | changes)


@pytest.mark.parametrize('changes', [
    {'mode': 'search'}, {'mode': 'creator'}, {'platform': 'xhs'},
    {'resolved_search_terms': ['topic']}, {'creator_url': CREATOR},
    {'unused_search_terms': ['unused']},
    {'recall_plan': {'strategy': 'temporary_terms', 'temporary_terms': ['topic']}},
    {'execution': execution_payload('search')},
])
def test_detail_confirmation_rejects_cross_mode_and_recall_inputs(changes):
    payload = resolution_payload() | changes
    payload['config_hash'] = confirmed_configuration_hash({
        key: value for key, value in payload.items() if key not in ('config_hash', 'unused_search_terms')})
    with pytest.raises(ValidationError):
        ConfirmationResolution.model_validate(payload)


def test_post_target_is_frozen_inside_existing_hash_input():
    payload = resolution_payload()
    original = ConfirmationResolution.model_validate(payload)
    payload['execution']['post_url'] = B
    with pytest.raises(ValidationError, match='config_hash does not match'):
        ConfirmationResolution.model_validate(payload)
    payload['config_hash'] = confirmed_configuration_hash({k: v for k, v in payload.items() if k != 'config_hash'})
    changed = ConfirmationResolution.model_validate(payload)
    assert changed.config_hash != original.config_hash
    assert changed.execution.post_url == B
    assert 'post_url' not in changed.model_dump(mode='json')


@pytest.mark.parametrize('mode', ['search', 'creator'])
def test_ordinary_complete_serialization_and_hash_are_unchanged(mode):
    raw = execution_payload(mode)
    parsed = ResolvedExecutionConfiguration.model_validate(raw)
    assert parsed.model_dump(mode='json') == raw
    resolution = resolution_payload(mode)
    parsed_resolution = ConfirmationResolution.model_validate(resolution)
    assert parsed_resolution.model_dump(mode='json') == dict(resolution, requested_parameters=None)
    assert parsed_resolution.config_hash == {
        'search': 'eaf7acbd6a5f5d311dcda20f2dc0e08f0604e9b2a0a7c5f766e316f58c9af667',
        'creator': '79226d81be952df8dc755abedb73e0a1e5fd251d3fed17e6178aa10044fb28b8',
    }[mode]  # Verified against the unchanged 41163e4 contracts.
    assert parsed_resolution.config_hash == confirmed_configuration_hash({
        k: v for k, v in resolution.items() if k != 'config_hash'})
    collection = CollectionConfiguration.model_validate(
        dict(crawl_mode=mode, **({'keywords': ['topic']} if mode == 'search' else {'creator_url': CREATOR})))
    assert collection.model_dump(mode='json') == dict(
        crawl_mode=mode, keyword_source='keyword', search_sort='general',
        keywords=['topic'] if mode == 'search' else [],
        creator_url=CREATOR if mode == 'creator' else '', display_name='', start_page=1,
        max_notes=5, max_total_notes=5, max_comments=300, max_concurrency=1,
        max_items_per_minute=5, crawler_account_id=None, get_sub_comment=False,
        collect_comments=True, collect_media=True, run_crawler=True, source_output_id=None)

    with pytest.raises(ValidationError, match='post_url is only allowed'):
        ResolvedExecutionConfiguration.model_validate(raw | {'post_url': A})
    with pytest.raises(ValidationError, match='post_url is only allowed'):
        CollectionConfiguration.model_validate(collection.model_dump() | {'post_url': A})


def test_legacy_versions_do_not_gain_detail_entry():
    with pytest.raises(ValidationError):
        LegacyInvestigationDraftConfigurationV3(platform='dy', investigation=dict(mode='detail', post_url=A))
    with pytest.raises(ValidationError, match='detail execution requires v4'):
        ConfirmedConfigurationSnapshot.model_validate(dict(schema_version='investigation-run-config-v2',
            draft_id='draft', draft_revision=1, title='Title', objective='Objective',
            draft_configuration=dict(platform='dy', collection=dict(keywords=['topic'])),
            execution=execution_payload()))
    raw = resolution_payload('creator')
    raw['execution'] = execution_payload()
    raw['audit_policy'] = POLICY
    raw['config_hash'] = confirmed_configuration_hash({k: v for k, v in raw.items() if k != 'config_hash'})
    with pytest.raises(ValidationError, match='detail execution requires v4'):
        ConfirmationResolutionV3.model_validate(raw)
    with pytest.raises(ValidationError, match='detail execution requires v4'):
        ConfirmedConfigurationSnapshotV3.model_validate(dict(raw,
            schema_version='investigation-run-config-v3', draft_id='draft', draft_revision=1,
            title='Title', objective='Objective', max_notes=1, confirmed_by='owner', confirmed_at='now'))


def test_detail_snapshot_rejects_unused_recall_terms():
    with pytest.raises(ValidationError, match='cannot contain recall'):
        ConfirmedConfigurationSnapshotV4.model_validate(snapshot_payload() | {'unused_search_terms': ['topic']})
