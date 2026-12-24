"""Attachments use the existing durable turn boundary, not a second chat flow."""
import asyncio
from io import BytesIO

import pytest
from PIL import Image
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from backend.api.contracts import CreateInvestigationTurnRequest
from backend.api.investigation_conversation import CreateWorkspaceTurnRequest
from backend.investigation.store import InvestigationStore
from backend.investigation_creation.principal import Principal
from backend.uploaded_media import UploadedMediaError
from test_investigation_creation_conversation import creation_stack


P = Principal('principal-a')


def upload(stack, session_id, key='image-1', filename='photo.png'):
    data = BytesIO()
    Image.new('RGB', (8, 8), 'blue').save(data, format='PNG')
    data.seek(0)
    return asyncio.run(stack['app_service'].attachments.receive(
        UploadFile(data, filename=filename), principal=P.id,
        session_id=session_id, idempotency_key=key,
    ))


def test_only_workspace_turns_accept_attachment_only_input():
    assert CreateWorkspaceTurnRequest(client_message_id='one', attachment_ids=['asset']).content == ''
    with pytest.raises(ValidationError):
        CreateWorkspaceTurnRequest(client_message_id='one', content=' ')
    with pytest.raises(ValidationError):
        CreateWorkspaceTurnRequest(client_message_id='one', attachment_ids=['asset', 'asset'])
    # The unrelated report-only message endpoint keeps its existing contract.
    with pytest.raises(ValidationError):
        CreateInvestigationTurnRequest(client_message_id='one', content='')


def test_attachment_only_turn_persists_and_replays_without_creating_task(creation_stack):
    stack = creation_stack
    chat = stack['conversation']
    session = chat.create_session(principal=P)
    asset = upload(stack, session.id)
    args = dict(client_message_id='files-only', content='', principal=P, attachment_ids=[asset['id']])
    turn, replay = chat.accept_message(session.id, **args)
    assert not replay
    again, replay = chat.accept_message(session.id, **args)
    assert replay and again.id == turn.id
    reopened = InvestigationStore(chat.store.db_path)
    message = reopened.get_user_message_for_turn(turn.id)
    assert message.content == ''
    assert message.metadata['attachments'][0]['id'] == asset['id']
    assert 'path' not in message.metadata['attachments'][0]
    response = stack['client'].get(f'/api/investigation-workspaces/{session.id}/messages')
    assert response.status_code == 200
    assert response.json()[0]['attachments'][0]['filename'] == 'photo.png'
    with stack['creation_store']._connect() as db:
        assert db.execute('SELECT count(*) FROM investigation_drafts').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM investigation_runs').fetchone()[0] == 0
    chat.execute_turn(turn.id)
    assert chat.store.get_turn(turn.id).status == 'completed'
    assert chat.store.get_user_message_for_turn(turn.id).content == ''


def test_changed_attachment_list_conflicts_with_same_message_identity(creation_stack):
    stack = creation_stack
    chat = stack['conversation']
    session = chat.create_session(principal=P)
    a = upload(stack, session.id, 'a')
    b = upload(stack, session.id, 'b')
    assert a['id'] != b['id']  # identical bytes are still separate user materials
    chat.accept_message(session.id, client_message_id='same', content='分析', principal=P, attachment_ids=[a['id']])
    from backend.investigation.errors import ClientMessageConflictError
    with pytest.raises(ClientMessageConflictError):
        chat.accept_message(session.id, client_message_id='same', content='分析', principal=P, attachment_ids=[b['id']])


def test_attachment_cannot_be_used_in_another_session(creation_stack):
    stack = creation_stack
    chat = stack['conversation']
    first = chat.create_session(principal=P)
    second = chat.create_session(principal=P)
    asset = upload(stack, first.id)
    with pytest.raises(UploadedMediaError):
        chat.accept_message(second.id, client_message_id='foreign', content='', principal=P, attachment_ids=[asset['id']])
    assert chat.store.get_turn_by_client_message(second.id, 'foreign') is None
    response = stack['client'].post(f'/api/investigation-workspaces/{second.id}/turns',
        json={'client_message_id': 'foreign-http', 'attachment_ids': [asset['id']]})
    assert response.status_code == 404


def test_attachment_context_uses_sent_metadata_and_text_metadata_stays_unchanged(creation_stack):
    stack = creation_stack
    chat = stack['conversation']
    session = chat.create_session(principal=P)
    asset = upload(stack, session.id)
    upload(stack, session.id, 'unsent', 'unsent.png')
    chat.accept_message(session.id, client_message_id='attached', content='仅供参考', principal=P, attachment_ids=[asset['id']])
    context = chat._turn_context(chat.get_workspace_state(session.id, principal=P))
    assert asset['id'] in context and '仅供参考' in context
    assert 'unsent.png' not in context
    other = chat.create_session(principal=P)
    turn, _ = chat.accept_message(other.id, client_message_id='text', content='你好', principal=P)
    assert chat.store.get_user_message_for_turn(turn.id).metadata == {}
