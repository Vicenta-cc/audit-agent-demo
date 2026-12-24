import pytest

from backend.investigation_creation.contracts import CreateDraftCommand, UpdateDraftCommand, ConfirmAndQueueCommand, QueryInvestigationOptions
from backend.investigation_creation.errors import ConfigurationValidationError, DraftAlreadyConfirmedError
from test_investigation_creation_conversation import creation_stack
from test_upload_attachment_messages import P, upload
from test_ruleset_proposal_presentation import content
from test_investigation_rounds import rounds


def source(stack, count=2, uploads=None):
    app = stack['app_service']
    session = stack['conversation'].create_session(principal=P)
    if uploads is None:
        assets = [upload(stack, session.id, str(i)) for i in range(count)]
    else:
        import asyncio
        from io import BytesIO
        from starlette.datastructures import UploadFile
        assets = [asyncio.run(app.attachments.receive(UploadFile(BytesIO(data), filename=name),
            principal=P.id, session_id=session.id, idempotency_key=str(i)))
            for i, (name, data) in enumerate(uploads)]
    stack['conversation'].accept_message(session.id, client_message_id='sent', content='', principal=P,
                                         attachment_ids=[a['id'] for a in assets])
    manifest = app.build_upload_manifest([a['id'] for a in assets], principal=P, session_id=session.id)
    rule = app.query_investigation_options(QueryInvestigationOptions(), principal=P).ruleset_revisions[0]
    command = CreateDraftCommand(title='素材审核', objective='逐一审核', configuration={
        'platform': 'local', 'investigation': {'mode': 'upload', 'upload_manifest': manifest.model_dump(mode='json')},
        'judgement': {'strategy': 'existing_ruleset', 'ruleset_revision_id': rule.id,
                      'expected_ruleset_version': rule.version, 'expected_ruleset_content_hash': rule.content_hash}})
    return app, session, assets, command


def test_sent_only_owner_and_canonical_metadata(creation_stack):
    app, session, assets, command = source(creation_stack)
    unsent = upload(creation_stack, session.id, 'unsent')
    with pytest.raises(ConfigurationValidationError):
        app.build_upload_manifest([unsent['id']], principal=P, session_id=session.id)
    other = creation_stack['conversation'].create_session(principal=P)
    with pytest.raises(ConfigurationValidationError):
        app.build_upload_manifest([assets[0]['id']], principal=P, session_id=other.id)
    data = command.model_dump(mode='json')
    data['configuration']['investigation']['upload_manifest']['assets'][0]['filename'] = 'forged.png'
    with pytest.raises(ConfigurationValidationError):
        app.create_draft(CreateDraftCommand.model_validate(data), principal=P, session_id=session.id)
    with app.store._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_drafts').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 0


def test_edit_order_remove_preserves_rules_and_objective_and_title_without_session(creation_stack):
    app, session, assets, command = source(creation_stack)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    config = draft.configuration.model_dump(mode='json')
    config['investigation']['upload_manifest']['assets'].reverse()
    updated = app.update_draft(UpdateDraftCommand(draft_id=draft.id, expected_revision=1, configuration=config), principal=P)
    assert updated.objective == draft.objective and updated.configuration.judgement == draft.configuration.judgement
    assert updated.configuration.investigation.upload_manifest.assets[0].id == assets[1]['id']
    config['investigation']['upload_manifest']['assets'].pop()
    updated = app.update_draft(UpdateDraftCommand(draft_id=draft.id, expected_revision=2, configuration=config), principal=P)
    updated = app.update_draft(UpdateDraftCommand(draft_id=draft.id, expected_revision=3, title='新标题'), principal=P)
    assert updated.title == '新标题' and len(updated.configuration.investigation.upload_manifest.assets) == 1
    config['platform'] = 'xhs'
    config['investigation'] = {'mode': 'search', 'recall_plan': {'strategy': 'temporary_terms', 'terms': ['风险'], 'source_lexicon_ids': []}}
    switched = app.update_draft(UpdateDraftCommand(draft_id=draft.id, expected_revision=4,
        configuration=config), principal=P)
    assert switched.current_revision == 5
    assert switched.configuration.investigation.mode == 'search'
    assert switched.configuration.judgement == updated.configuration.judgement
    assert 'upload_manifest' not in switched.configuration.investigation.model_dump()


def test_confirmation_freezes_and_replay_does_not_revalidate_mutated_file(creation_stack):
    app, session, assets, command = source(creation_stack)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    confirm = ConfirmAndQueueCommand(draft_id=draft.id, expected_revision=1, confirmed=True, idempotency_key='freeze')
    run = app.confirm_and_queue(confirm, principal=P)
    assert run.confirmed_configuration['execution']['upload_manifest'] == command.configuration.investigation.upload_manifest.model_dump(mode='json')
    with pytest.raises(DraftAlreadyConfirmedError):
        app.update_draft(UpdateDraftCommand(draft_id=draft.id, expected_revision=1, title='changed'), principal=P)
    path = app.attachments.get_path(assets[0]['id'], principal=P.id, session_id=session.id)
    path.write_bytes(b'x' * assets[0]['size'])
    assert app.confirm_and_queue(confirm, principal=P).id == run.id


def test_corrupted_file_blocks_confirmation_before_run(creation_stack):
    app, session, assets, command = source(creation_stack)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    path = app.attachments.get_path(assets[0]['id'], principal=P.id, session_id=session.id)
    path.write_bytes(b'x' * assets[0]['size'])
    with pytest.raises(ConfigurationValidationError):
        app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id, expected_revision=1, confirmed=True, idempotency_key='bad'), principal=P)
    with app.store._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 0


@pytest.mark.parametrize('tamper', ['order', 'count', 'database'])
def test_freeze_rechecks_inputs_inside_write_fence(creation_stack, monkeypatch, tamper):
    app, session, assets, command = source(creation_stack)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    original = app.store.confirm_and_queue

    def intercept(*args, **kwargs):
        if tamper == 'database':
            with app.store._connect() as db:
                db.execute('UPDATE uploaded_media SET sha256=? WHERE id=?', ('0' * 64, assets[0]['id']))
        else:
            from copy import deepcopy
            kwargs['resolved_configuration'] = deepcopy(kwargs['resolved_configuration'])
            items = kwargs['resolved_configuration']['upload_manifest']['assets']
            items.reverse() if tamper == 'order' else items.pop()
        return original(*args, **kwargs)

    monkeypatch.setattr(app.store, 'confirm_and_queue', intercept)
    with pytest.raises(ConfigurationValidationError):
        app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id, expected_revision=1,
                                                     confirmed=True, idempotency_key='tampered'), principal=P)
    with app.store._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 0
    assert app.get_draft(draft.id, principal=P).status.value == 'DRAFT'


def test_upload_copy_round_keeps_original_frozen_and_rejects_unbound_sources(rounds, content):
    from copy import deepcopy
    from test_investigation_rounds import call
    from backend.investigation_creation.rounds import draft_ids

    stack = rounds
    from test_unified_draft_configuration import prepare, call as configure
    first, _, _, rule, _, _ = prepare(stack, content, formal_rules=True)
    app = stack['app_service']
    session = stack['conversation'].store.get_session(first['session_id'])
    assets = [upload(stack, session.id, str(i)) for i in range(2)]
    turn, _ = stack['conversation'].accept_message(session.id, client_message_id='round-files',
        content='审核这些文件', principal=P, attachment_ids=[a['id'] for a in assets])
    stack['sid'] = session.id
    created, _, _ = configure(stack, session.id, dict(operation='create', scope_decision='none',
        title='素材', objective='逐一审核', ruleset_ref=rule['resource_ref'],
        attachment_ids=[a['id'] for a in assets]), turn=turn)
    assert created['status'] == 'ok', created
    stack['conversation'].execute_turn(turn.id)
    assert stack['conversation'].store.get_turn(turn.id).status == 'completed'
    first_id = created['data']['draft']['id']
    first_run = app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=first_id,
        expected_revision=1, confirmed=True, idempotency_key='round-one'), principal=P)
    original = deepcopy(first_run.confirmed_configuration)
    copied = call(stack, 'copy_investigation_draft', {'source_draft_id': first_id})
    assert copied['status'] == 'ok', copied
    second = copied['data']['draft']
    assert second['id'] != first_id
    with app.store._connect() as db:
        assert draft_ids(db, session.id, P.id) == [first_id, second['id']]
    other = stack['conversation'].create_session(principal=P)
    denied = call(stack, 'copy_investigation_draft', {'source_draft_id': first_id}, sid=other.id)
    assert denied['status'] == 'error'
    unsent = upload(stack, session.id, 'unsent-copy')
    foreign = upload(stack, other.id, 'foreign-copy')
    stack['conversation'].accept_message(other.id, client_message_id='foreign-sent', content='',
        principal=P, attachment_ids=[foreign['id']])
    config = deepcopy(second['configuration'])
    for asset, source_session in [(unsent, session.id), (foreign, other.id)]:
        from backend.investigation_creation.upload_source import FIELDS
        config['investigation']['upload_manifest'] = {'session_id': source_session,
            'assets': [{key: asset[key] for key in FIELDS}]}
        with pytest.raises(ConfigurationValidationError):
            app.update_draft(UpdateDraftCommand(draft_id=second['id'], expected_revision=1,
                configuration=config), principal=P)
    added = upload(stack, session.id, 'new-round')
    stack['conversation'].accept_message(session.id, client_message_id='new-round-sent', content='',
        principal=P, attachment_ids=[added['id']])
    config['investigation']['upload_manifest'] = app.build_upload_manifest(
        [added['id'], assets[1]['id']], principal=P, session_id=session.id).model_dump(mode='json')
    updated = app.update_draft(UpdateDraftCommand(draft_id=second['id'], expected_revision=1,
        configuration=config), principal=P)
    second_run = app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=second['id'],
        expected_revision=updated.current_revision, confirmed=True, idempotency_key='round-two'), principal=P)
    assert [a['id'] for a in second_run.confirmed_configuration['execution']['upload_manifest']['assets']] == [added['id'], assets[1]['id']]
    assert app.store.get_run(first_run.id, principal=P.id).confirmed_configuration == original
    assert second_run.id != first_run.id


def test_closed_session_cannot_bind_or_confirm_upload(creation_stack):
    app, session, assets, command = source(creation_stack)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    creation_stack['conversation'].store.close_session(session.id)
    with pytest.raises(ConfigurationValidationError):
        app.build_upload_manifest([assets[0]['id']], principal=P, session_id=session.id)
    with pytest.raises(ConfigurationValidationError):
        app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id, expected_revision=1,
            confirmed=True, idempotency_key='closed'), principal=P)


def test_hashing_only_at_confirmation_outside_database_write_locks(creation_stack, monkeypatch):
    import hashlib
    import sqlite3
    from backend.investigation_creation import upload_source

    app, session, assets, command = source(creation_stack)
    digest = hashlib.file_digest
    calls = []

    def checked_digest(file, algorithm):
        # Both shared databases must remain writable while reading media bytes.
        for path in (app.store.db_path, creation_stack['jobs'].db_path):
            with sqlite3.connect(path, timeout=0.01) as connection:
                connection.execute('BEGIN IMMEDIATE')
                connection.rollback()
        calls.append(file.name)
        return digest(file, algorithm)

    monkeypatch.setattr(upload_source.hashlib, 'file_digest', checked_digest)
    draft = app.create_draft(command, principal=P, session_id=session.id)
    updated = app.update_draft(UpdateDraftCommand(draft_id=draft.id, expected_revision=1,
        title='只改标题'), principal=P)
    assert calls == []
    app.confirm_and_queue(ConfirmAndQueueCommand(draft_id=draft.id,
        expected_revision=updated.current_revision, confirmed=True, idempotency_key='hash-outside-lock'), principal=P)
    assert len(calls) == len(assets)
