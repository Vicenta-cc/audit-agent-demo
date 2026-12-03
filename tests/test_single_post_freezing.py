"""Detail targets use the production confirmation and frozen execution contract."""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import ValidationError

from backend.audit_agent.config import settings
from backend.audit_agent.job_store import JobStore
from backend.investigation_creation.contracts import (
    ConfirmationResolution, CreateDraftCommand, InvestigationConfiguration, InvestigationTaskParameters, confirmed_configuration_hash,
)
from backend.investigation_creation.errors import ConfigurationValidationError, DraftRevisionConflictError
from backend.investigation_creation.frozen import verified_job_configuration
from backend.investigation_creation.frozen_preview import confirmed_run_preview
from backend.investigation_creation.store import InvestigationCreationStore
from test_investigation_creation_conversation import creation_stack, _t1_temporary_arguments
from test_ruleset_proposal_presentation import content
from test_temporary_ruleset_execution import adapter, command
from test_unified_draft_configuration import P

A = 'https://www.douyin.com/video/7713537910259250825'
B = 'https://www.douyin.com/video/7713537910259250826'



def resolution_hash(payload):
    return confirmed_configuration_hash({key: value for key, value in payload.items()
        if key not in {'config_hash', 'requested_parameters', 'unused_search_terms'}})

@pytest.fixture
def freeze_stack(creation_stack):
    return creation_stack


def detail_draft(stack, body, formal):
    from test_single_post_target_flow import setup, turn, saved
    session, args = setup(stack, body, formal)
    result = turn(stack, session, args['post_source_quote'], args)
    return session, saved(stack, result['turn'].public_artifact['draft']['id'])


@pytest.mark.parametrize('formal', [False, True])
@pytest.mark.parametrize('global_limit', [10, 30])
def test_detail_preview_confirm_job_and_cold_reload(freeze_stack, content, formal, global_limit, monkeypatch):
    stack = freeze_stack
    monkeypatch.setattr(settings, 'investigation_max_posts', 30)
    stack['app_service'].resource_service.task_settings.save(
        InvestigationTaskParameters(max_total_notes=global_limit), 0)
    session, draft = detail_draft(stack, content, formal)
    app = stack['app_service']
    preview = app.get_confirmation_preview(draft.id, principal=P)
    assert preview.can_confirm, preview.blockers
    assert preview.post_url == A
    assert preview.estimated_max_contents == preview.max_notes == 1
    assert preview.effective_parameters.max_notes == preview.effective_parameters.max_total_notes == preview.effective_parameters.analyze_limit == 1
    confirm = command(draft).model_copy(update={'expected_task_settings_revision': preview.task_settings_revision})
    run = app.confirm_and_queue(confirm, principal=P)
    assert app.confirm_and_queue(confirm, principal=P).id == run.id
    frozen = run.confirmed_configuration
    assert frozen['execution']['post_url'] == A
    assert frozen['execution']['crawl_mode'] == 'detail'
    assert frozen['execution']['keyword'] == frozen['execution']['creator_url'] == ''
    assert frozen['execution']['max_notes'] == frozen['execution']['max_total_notes'] == frozen['execution']['analyze_limit'] == 1
    execution = adapter(stack)
    job_id = execution.ensure_job(run)
    assert execution.ensure_job(run) == job_id
    cold_store = InvestigationCreationStore(stack['creation_store'].db_path)
    cold_run = cold_store.get_run(run.id, principal=P.id)
    cold_execution = adapter(stack)
    cold_execution.creation_store = cold_store
    job = JobStore(stack['resource_db']).get(job_id)
    assert job['post_url'] == job['effective_config']['post_url'] == A
    verified = cold_execution.verify_run_job(cold_run)
    revision = cold_execution.revision_store.get(job['current_audit_config_revision_id'])
    assert verified_job_configuration(frozen['execution'], job, revision) == verified
    assert verified['post_url'] == A
    assert cold_execution.ensure_job(cold_run) == job_id
    assert len(JobStore(stack['resource_db']).list()) == 1
    assert job['status'] == 'queued'

    def unexpected(*args, **kwargs):
        raise AssertionError('frozen card must not read mutable resources/settings')

    monkeypatch.setattr(settings, 'investigation_max_posts', 7)
    monkeypatch.setattr(app.resource_service, 'confirmation_preview', unexpected)
    monkeypatch.setattr(app.resource_service, 'query_options', unexpected)
    monkeypatch.setattr(app.resource_service.task_settings, 'get', unexpected)
    card = confirmed_run_preview(cold_run)
    assert card.post_url == A
    assert card.max_notes == card.estimated_max_contents == card.effective_parameters.max_total_notes == 1
    assert card.effective_parameters.max_notes == card.effective_parameters.analyze_limit == 1
    response = stack['client'].get(f'/api/investigation-workspaces/{session}/state')
    assert response.status_code == 200, response.text
    assert response.json()['draft_artifact']['confirmation_preview']['post_url'] == A
    assert cold_store.get_run(run.id, principal=P.id).confirmed_configuration == frozen


@pytest.mark.parametrize('formal', [False, True])
def test_target_revision_rejects_stale_confirmation_and_changes_hash(freeze_stack, content, formal):
    from test_single_post_target_flow import turn, saved
    stack = freeze_stack
    session, draft = detail_draft(stack, content, formal)
    app = stack['app_service']
    before = app.resource_service.resolve_confirmation(draft, principal=P)
    quote = '改查这条视频 ' + B
    result = turn(stack, session, quote, dict(operation='update', draft_id=draft.id,
        expected_revision=draft.current_revision, post_url=B, post_source_quote=quote))
    updated = saved(stack, result['turn'].public_artifact['draft']['id'])
    assert updated.current_revision == draft.current_revision + 1
    with pytest.raises(DraftRevisionConflictError):
        app.confirm_and_queue(command(draft), principal=P)
    after = app.resource_service.resolve_confirmation(updated, principal=P)
    assert before.config_hash != after.config_hash
    target_only = before.model_dump(mode='json')
    target_only['execution']['post_url'] = B
    assert resolution_hash(target_only) != before.config_hash
    run = app.confirm_and_queue(command(updated), principal=P)
    assert run.confirmed_configuration['execution']['post_url'] == B
    assert app.confirm_and_queue(command(updated), principal=P).id == run.id


@pytest.mark.parametrize('formal', [False, True])
@pytest.mark.parametrize('where', ['resolution', 'resolved_configuration'])
def test_store_rejects_target_forgery_inside_transaction(freeze_stack, content, formal, where):
    stack = freeze_stack
    _, draft = detail_draft(stack, content, formal)
    store = stack['creation_store']
    original = store.confirm_and_queue

    def forged(*args, **kwargs):
        kwargs = {key: deepcopy(value) for key, value in kwargs.items()}
        if where == 'resolution':
            payload = kwargs['confirmation_resolution']
            payload['execution']['post_url'] = B
            payload['config_hash'] = resolution_hash(payload)
            ConfirmationResolution.model_validate(payload)
            kwargs['resolved_configuration']['post_url'] = B
        else:
            kwargs['resolved_configuration']['post_url'] = B
        return original(*args, **kwargs)

    with patch.object(store, 'confirm_and_queue', forged):
        with pytest.raises(ConfigurationValidationError) as error:
            stack['app_service'].confirm_and_queue(command(draft), principal=P)
        assert error.value.code == 'CONFIGURATION_INVALID'
    with store._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_runs').fetchone()[0] == 0
    assert not JobStore(stack['resource_db']).list()


@pytest.mark.parametrize('formal', [False, True])
@pytest.mark.parametrize('mutation', ['missing', 'changed'])
def test_job_missing_or_changed_target_is_rejected_after_reopen(freeze_stack, content, formal, mutation):
    stack = freeze_stack
    _, draft = detail_draft(stack, content, formal)
    run = stack['app_service'].confirm_and_queue(command(draft), principal=P)
    execution = adapter(stack)
    job_id = execution.ensure_job(run)
    job = execution.job_store.get(job_id)
    effective = deepcopy(job['effective_config'])
    if mutation == 'missing':
        effective.pop('post_url')
    else:
        effective['post_url'] = B
    execution.job_store.update(job_id, effective_config=effective)
    cold = adapter(stack)
    with pytest.raises(RuntimeError, match='post_url'):
        cold.ensure_job(run)
    with pytest.raises(ValueError, match='post_url'):
        cold.verify_run_job(run)
    assert JobStore(stack['resource_db']).get(job_id)['effective_config'] == effective


@pytest.mark.parametrize('formal', [False, True])
def test_deleted_test_job_is_reconstructed_from_frozen_run(freeze_stack, content, formal):
    stack = freeze_stack
    _, draft = detail_draft(stack, content, formal)
    run = stack['app_service'].confirm_and_queue(command(draft), principal=P)
    execution = adapter(stack)
    job_id = execution.ensure_job(run)
    original = execution.verify_run_job(run)
    # Only this test's temporary SQLite database is changed.
    with execution.job_store._connect() as db:
        db.execute('DELETE FROM task_audit_config_revisions WHERE job_id=?', (job_id,))
        db.execute('DELETE FROM jobs WHERE id=?', (job_id,))
    cold = adapter(stack)
    cold.creation_store = InvestigationCreationStore(stack['creation_store'].db_path)
    persisted = cold.creation_store.get_run(run.id, principal=P.id)
    assert cold.ensure_job(persisted) == job_id
    restored = cold.verify_run_job(persisted)
    assert restored == original
    assert JobStore(stack['resource_db']).get(job_id)['effective_config']['post_url'] == A


@pytest.mark.parametrize('formal', [False, True])
def test_detail_confirmation_preserves_shared_account_requirement(creation_stack, content, formal):
    stack = creation_stack
    _, draft = detail_draft(stack, content, formal)
    app = stack['app_service']
    accounts = app.resource_service.crawler_account_store
    for account in accounts.list(platform='dy'):
        accounts.update(account['id'], status='disabled')
    preview = app.get_confirmation_preview(draft.id, principal=P)
    assert not preview.can_confirm
    assert 'collection_service_unavailable' in [item.code for item in preview.blockers]
    with pytest.raises(ConfigurationValidationError) as error:
        app.confirm_and_queue(command(draft), principal=P)
    assert error.value.code == 'collection_service_unavailable'
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_runs').fetchone()[0] == 0
    assert not JobStore(stack['resource_db']).list()


def test_legacy_resolver_rejects_detail_before_resource_lookup(creation_stack):
    configuration = InvestigationConfiguration.model_validate({
        'platform': 'dy', 'collection': {'crawl_mode': 'detail', 'post_url': A,
                                        'max_notes': 1, 'max_total_notes': 1}})
    resolver = creation_stack['app_service'].configuration_resolver
    with patch.object(resolver.policy_store, 'get', side_effect=AssertionError('no legacy lookup')):
        with pytest.raises(ConfigurationValidationError, match='current draft confirmation flow'):
            resolver.resolve(configuration)
    assert not JobStore(creation_stack['resource_db']).list()


def test_global_100_remains_outside_existing_supported_limit():
    # The original request's 100 case is not a legal global setting: the existing
    # product contract caps it at 30. Detail freezing must not widen that contract.
    with pytest.raises(ValidationError) as error:
        InvestigationTaskParameters(max_total_notes=100)
    assert any(item['loc'] == ('max_total_notes',) and item['type'] == 'less_than_equal'
               for item in error.value.errors())


@pytest.mark.parametrize('mode', ['search', 'creator'])
def test_ordinary_formal_draft_cannot_receive_detail_resolution(freeze_stack, content, mode):
    stack = freeze_stack
    app = stack['app_service']
    _, detail = detail_draft(stack, content, formal=True)
    replacement = app.resource_service.resolve_confirmation(detail, principal=P).model_dump(mode='json')
    args = _t1_temporary_arguments(stack)
    if mode == 'creator':
        args['configuration']['platform'] = 'dy'
        args['configuration']['investigation'] = {
            'mode': 'creator', 'creator_url': 'https://www.douyin.com/user/MS4wLjABAAAAfixture'}
    ordinary = app.create_draft(CreateDraftCommand.model_validate(args), principal=P)
    original = stack['creation_store'].confirm_and_queue

    def forged(*args, **kwargs):
        kwargs['confirmation_resolution'] = deepcopy(replacement)
        kwargs['resolved_configuration'] = deepcopy(replacement['execution'])
        return original(*args, **kwargs)

    with patch.object(stack['creation_store'], 'confirm_and_queue', forged):
        with pytest.raises(ConfigurationValidationError) as error:
            app.confirm_and_queue(command(ordinary), principal=P)
    assert error.value.code == 'CONFIGURATION_INVALID'
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM investigation_runs').fetchone()[0] == 0
    assert not JobStore(stack['resource_db']).list()


def ordinary_baseline(tmp_path):
    """Deterministic real confirmation, also executed against unmodified 41163e4."""
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 12, 2, 1, 2, 3, tzinfo=timezone.utc)
            return value if tz else value.replace(tzinfo=None)

    counter = iter(range(1, 10000))
    def uuid4():
        return UUID(int=next(counter) << 96)

    with ExitStack() as patches:
        for name, module in list(sys.modules.items()):
            if name.startswith('backend.') and module is not None:
                if getattr(module, 'uuid4', None) is not None:
                    patches.enter_context(patch.object(module, 'uuid4', uuid4))
                if getattr(module, 'datetime', None) is datetime:
                    patches.enter_context(patch.object(module, 'datetime', FixedDatetime))
        patches.enter_context(patch.object(settings, 'investigation_max_posts', 30))
        generator = creation_stack.__wrapped__(tmp_path)
        stack = next(generator)
        try:
            result = {}
            for mode in ('search', 'creator'):
                args = _t1_temporary_arguments(stack)
                if mode == 'creator':
                    args['configuration']['platform'] = 'dy'
                    args['configuration']['investigation'] = {
                        'mode': 'creator', 'creator_url': 'https://www.douyin.com/user/MS4wLjABAAAAfixture'}
                draft = stack['app_service'].create_draft(CreateDraftCommand.model_validate(args), principal=P)
                run = stack['app_service'].confirm_and_queue(command(draft, key=mode), principal=P)
                execution = adapter(stack)
                job_id = execution.ensure_job(run)
                job = execution.job_store.get(job_id)
                result[mode] = {'snapshot': run.confirmed_configuration,
                    'execution': execution.verify_run_job(run),
                    'effective_config': job['effective_config'],
                    'config_hash': run.confirmed_configuration['config_hash']}
            return result
        finally:
            generator.close()


def test_search_creator_match_original_41163e4_snapshots_execution_and_hash(tmp_path):
    expected = json.loads((Path(__file__).parent / 'fixtures/single_post/step3_baseline_41163e4.json').read_text())
    actual = ordinary_baseline(tmp_path)
    assert actual == expected['cases']
    for case in actual.values():
        assert 'post_url' not in case['snapshot']
        assert 'post_url' not in case['execution']
        assert 'post_url' not in case['effective_config']
