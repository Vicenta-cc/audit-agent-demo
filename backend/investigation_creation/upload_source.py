"""Canonical attachment binding shared by draft mutations and the freeze fence."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from .errors import ConfigurationValidationError

FIELDS = ('id', 'filename', 'media_type', 'content_type', 'size', 'sha256')


def invalid(message):
    raise ConfigurationValidationError(message, code='UPLOAD_SOURCE_INVALID')


def manifest(configuration):
    mode = getattr(configuration, 'investigation', None)
    return mode.upload_manifest if getattr(mode, 'mode', None) == 'upload' else None


def validate_records(connection, value, *, principal, root, verify_content=False):
    """Read records through the caller's write transaction; never trust API metadata."""
    for asset in value.assets:
        if not re.fullmatch(r'attachment:[0-9a-f]{32}', asset.id):
            invalid('附件标识无效。')
        row = connection.execute(
            'SELECT * FROM uploaded_media WHERE id=? AND owner_principal=? AND session_id=? AND status=?',
            (asset.id, principal, value.session_id, 'ready'),
        ).fetchone()
        if row is None or any(row[key] != getattr(asset, key) for key in FIELDS):
            invalid('附件已变化或不属于当前会话。')
        path = Path(root) / (asset.id.split(':', 1)[1] + '.media')
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size != asset.size:
                invalid('附件文件已不可用。')
            if verify_content:
                with path.open('rb') as source:
                    digest = hashlib.file_digest(source, 'sha256').hexdigest()
                if digest != asset.sha256:
                    invalid('附件文件校验失败，请重新上传。')
        except OSError as exc:
            raise ConfigurationValidationError('附件文件已不可用。', code='UPLOAD_SOURCE_INVALID') from exc


def validate_transition(configuration, previous=None):
    current, prior = manifest(configuration), manifest(previous)
    # Editable drafts may replace their source. The mutation boundary protects
    # confirmed drafts; attachment ownership and session checks still apply.
    if current is not None and prior is not None and current.session_id != prior.session_id:
        invalid('不能改变上传素材所属会话。')
    return current


def build_manifest(application, ids, *, principal, session_id, verify_content=False):
    from .contracts import UploadManifest
    store = application.conversation_store
    if store is None:
        invalid('上传素材需要有效的当前会话。')
    session = store.get_session(session_id)
    if session.owner_principal != principal.id or session.scope_type != 'creation' or session.status != 'active':
        invalid('上传素材不属于当前会话。')
    sent = {asset['id'] for message in store.list_messages(session_id, include_tool_messages=False)
            if message.role == 'user' for asset in message.metadata.get('attachments', [])}
    if not ids or any(asset_id not in sent for asset_id in ids):
        invalid('仅可选择已经发送到当前会话的附件。')
    records = application.attachments.resolve(ids, principal=principal.id, session_id=session_id)
    value = UploadManifest(session_id=session_id, assets=[{key: record[key] for key in FIELDS} for record in records])
    with application.store._connect() as connection:
        validate_records(connection, value, principal=principal.id, root=application.attachments.root, verify_content=verify_content)
    return value


def validate_configuration(application, configuration, *, principal, session_id='', previous=None, verify_content=False):
    value = validate_transition(configuration, previous)
    if value is None:
        return configuration
    if session_id and value.session_id != session_id:
        invalid('上传素材不属于当前会话。')
    canonical = build_manifest(application, [asset.id for asset in value.assets],
                               principal=principal, session_id=session_id or value.session_id, verify_content=verify_content)
    if value != canonical:
        invalid('上传素材元数据与已保存附件不一致。')
    return configuration


def validate_selected_upload(value, memberships, refs, results=None):
    """Validate actual persisted input/result identities against the frozen list."""
    from .contracts import UploadManifest
    value = UploadManifest.model_validate(value)
    expected = {asset.id: (index, asset.model_dump(mode='json')) for index, asset in enumerate(value.assets)}
    members = {item['content_key']: item for item in memberships}
    sources = {item['content_key']: item for item in refs}
    if (len(members) != len(memberships) or len(sources) != len(refs)
            or set(members) != set(expected) or set(sources) != set(expected)):
        raise ValueError('uploaded membership differs from the complete frozen list')
    for key, (index, asset) in expected.items():
        item = dict(sources[key]['item'])
        # Generic ingestion adds the route field to every hydrated item.
        if item.get('collection_route_provenance') is None:
            item.pop('collection_route_provenance', None)
        canonical = dict(note_id=key, title=asset['filename'],
                         upload_attachment=asset, upload_order=index)
        if (members[key]['platform'] != 'local' or sources[key]['platform'] != 'local'
                or item != canonical or sources[key].get('comments')):
            raise ValueError('uploaded material identity, metadata or order differs from frozen input')
    if results is not None:
        completed = {key for key, item in members.items() if item['analyze_status'] == 'completed'}
        actual = {item.get('content_key') for item in results}
        if actual != completed or len(actual) != len(results):
            raise ValueError('uploaded results differ from completed frozen materials')
