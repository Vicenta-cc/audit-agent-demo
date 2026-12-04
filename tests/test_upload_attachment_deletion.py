"""Workspace erasure commits attachment cleanup receipts before touching files."""
from pathlib import Path
import sqlite3

from fastapi import HTTPException
import pytest

from backend.investigation_creation.principal import Principal
from backend.uploaded_media import UploadedMediaError
from test_investigation_creation_conversation import creation_stack
from test_upload_attachment_messages import upload
from test_workspace_deletion import install


P = Principal("principal-a")


def pending(stack):
    with sqlite3.connect(stack["creation_store"].db_path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_attachment_cleanup'").fetchone():
            return []
        return db.execute("SELECT workspace_id,owner_principal,asset_id FROM workspace_attachment_cleanup").fetchall()


def test_delete_cleans_only_workspace_assets_and_preserves_task_copies(creation_stack, tmp_path):
    stack = creation_stack
    service = install(stack, tmp_path)
    first = stack["conversation"].create_session(principal=P)
    other = stack["conversation"].create_session(principal=P)
    asset = upload(stack, first.id)
    kept = upload(stack, other.id)
    assets = stack["app_service"].attachments
    path = assets.get_path(asset["id"], principal=P.id, session_id=first.id)
    kept_path = assets.get_path(kept["id"], principal=P.id, session_id=other.id)
    task_copy = tmp_path / "outputs" / "task" / "file.png"
    task_copy.parent.mkdir(parents=True)
    task_copy.write_bytes(path.read_bytes())
    service.delete(first.id, principal_id=P.id)
    assert not path.exists() and kept_path.exists() and task_copy.exists()
    assert pending(stack) == []
    with pytest.raises(UploadedMediaError):
        assets.resolve([asset["id"]], principal=P.id, session_id=first.id)
    assert assets.resolve([kept["id"]], principal=P.id, session_id=other.id)
    service.delete(first.id, principal_id=P.id)


def test_runtime_failure_rolls_back_attachment_rows_and_cleanup_queue(creation_stack, tmp_path, monkeypatch):
    stack = creation_stack
    service = install(stack, tmp_path)
    session = stack["conversation"].create_session(principal=P)
    asset = upload(stack, session.id)
    assets = stack["app_service"].attachments
    path = assets.get_path(asset["id"], principal=P.id, session_id=session.id)

    def fail(*args):
        raise OSError("runtime cleanup failed")

    monkeypatch.setattr(service, "_clear_runtime", fail)
    with pytest.raises(OSError):
        service.delete(session.id, principal_id=P.id)
    assert path.exists() and pending(stack) == []
    assert assets.resolve([asset["id"]], principal=P.id, session_id=session.id)
    assert stack["conversation"].get_session(session.id, principal=P).id == session.id


def test_unlink_failure_keeps_receipt_and_owner_checked_retry_finishes(creation_stack, tmp_path, monkeypatch):
    stack = creation_stack
    service = install(stack, tmp_path)
    session = stack["conversation"].create_session(principal=P)
    asset = upload(stack, session.id)
    assets = stack["app_service"].attachments
    path = assets.get_path(asset["id"], principal=P.id, session_id=session.id)
    original = Path.unlink

    def fail(self, *args, **kwargs):
        if self == path:
            raise PermissionError("simulated file lock")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    with pytest.raises(HTTPException) as error:
        service.delete(session.id, principal_id=P.id)
    assert error.value.status_code == 503
    assert path.exists()
    assert pending(stack) == [(session.id, P.id, asset["id"])]
    assert stack["client"].get(f"/api/investigation-workspaces/{session.id}").status_code == 404
    with pytest.raises(HTTPException) as error:
        service.delete(session.id, principal_id="another-user")
    assert error.value.status_code == 404 and path.exists()
    monkeypatch.setattr(Path, "unlink", original)
    # A new service instance reads the persisted cleanup receipt after restart.
    restarted = install(stack, tmp_path)
    restarted.delete(session.id, principal_id=P.id)
    assert not path.exists() and pending(stack) == []


def test_interruption_after_unlink_is_retryable(creation_stack, tmp_path, monkeypatch):
    stack = creation_stack
    service = install(stack, tmp_path)
    session = stack["conversation"].create_session(principal=P)
    asset = upload(stack, session.id)
    path = stack["app_service"].attachments.get_path(asset["id"], principal=P.id, session_id=session.id)
    original = Path.unlink

    def interrupt(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if self == path:
            raise KeyboardInterrupt("process stopped before deleting receipt")
        return result

    monkeypatch.setattr(Path, "unlink", interrupt)
    with pytest.raises(KeyboardInterrupt):
        service.delete(session.id, principal_id=P.id)
    assert not path.exists() and pending(stack)
    monkeypatch.setattr(Path, "unlink", original)
    service.delete(session.id, principal_id=P.id)
    assert pending(stack) == []


def test_unexpected_asset_owner_blocks_erasure(creation_stack, tmp_path):
    stack = creation_stack
    service = install(stack, tmp_path)
    session = stack["conversation"].create_session(principal=P)
    asset = upload(stack, session.id)
    path = stack["app_service"].attachments.get_path(asset["id"], principal=P.id, session_id=session.id)
    with sqlite3.connect(stack["creation_store"].db_path) as db:
        db.execute("UPDATE uploaded_media SET owner_principal='another-user' WHERE id=?", (asset["id"],))
    with pytest.raises(HTTPException) as error:
        service.delete(session.id, principal_id=P.id)
    assert error.value.status_code == 409
    assert path.exists() and pending(stack) == []
    assert stack["conversation"].get_session(session.id, principal=P).id == session.id


def test_asset_symlink_never_deletes_its_target(creation_stack, tmp_path):
    stack = creation_stack
    service = install(stack, tmp_path)
    session = stack["conversation"].create_session(principal=P)
    asset = upload(stack, session.id)
    path = stack["app_service"].attachments.get_path(asset["id"], principal=P.id, session_id=session.id)
    outside = tmp_path / "protected.mp4"
    outside.write_bytes(b"must remain")
    path.unlink()
    path.symlink_to(outside)
    service.delete(session.id, principal_id=P.id)
    assert outside.read_bytes() == b"must remain"
    assert not path.is_symlink() and pending(stack) == []
