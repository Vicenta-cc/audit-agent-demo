"""Uploaded assets have private identities independent of filenames and content hashes."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import asyncio
import hashlib
import fcntl
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Callable
from uuid import uuid4

from . import validation


async def _disk(operation, *args):
    """Finish an in-flight write before cancellation can close or unlink its file."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def _flush(file):
    file.flush()
    os.fsync(file.fileno())


class UploadedMediaError(ValueError):
    def __init__(self, message: str, *, code: str = "ATTACHMENT_INVALID", status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class UploadedMediaStore:
    def __init__(self, db_path: Path, root: Path):
        self.db_path = Path(db_path).resolve()
        self.root = Path(root).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS uploaded_media (
                    id TEXT PRIMARY KEY,
                    owner_principal TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    media_type TEXT NOT NULL CHECK(media_type IN ('image', 'video')),
                    content_type TEXT NOT NULL,
                    size INTEGER NOT NULL CHECK(size > 0),
                    sha256 TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status = 'ready'),
                    created_at TEXT NOT NULL,
                    UNIQUE(owner_principal, session_id, idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS uploaded_media_session
                    ON uploaded_media(owner_principal, session_id, created_at, id);
            """)
        self._recover_unpublished()

    def _upload_lock(self):
        # Stable inode shared by API processes. Never replace or remove this file.
        return (self.root.parent / ("." + self.root.name + "-uploads.lock")).open("a+b")

    def _recover_unpublished(self):
        # A lazy store may open while another process uploads. Only reconcile
        # when no publisher holds the shared lifecycle lock.
        with self._upload_lock() as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                ready = {row[0] for row in db.execute("SELECT id FROM uploaded_media")}
                for path in self.root.iterdir():
                    if path.name.startswith(".upload-") or (
                        re.fullmatch(r"[0-9a-f]{32}\.media", path.name)
                        and "attachment:" + path.stem not in ready
                    ):
                        if path.is_file() or path.is_symlink():
                            path.unlink(missing_ok=True)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 30000")
        return db

    @staticmethod
    def public(record: dict) -> dict:
        return {key: record[key] for key in (
            "id", "filename", "media_type", "content_type", "size", "sha256", "status", "created_at")}

    def _path(self, attachment_id: str) -> Path:
        if not re.fullmatch(r"attachment:[0-9a-f]{32}", attachment_id):
            raise UploadedMediaError("附件不存在。", code="ATTACHMENT_NOT_FOUND", status_code=404)
        path = self.root / (attachment_id.split(":", 1)[1] + ".media")
        if path.is_symlink() or path.resolve().parent != self.root:
            raise UploadedMediaError("附件不可用。", code="ATTACHMENT_UNAVAILABLE", status_code=409)
        return path

    def _record(self, attachment_id: str, *, principal: str, session_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM uploaded_media WHERE id=? AND owner_principal=? AND session_id=?",
                             (attachment_id, principal, session_id)).fetchone()
        if row is None:
            raise UploadedMediaError("附件不存在。", code="ATTACHMENT_NOT_FOUND", status_code=404)
        return dict(row)

    def resolve(self, ids: list[str], *, principal: str, session_id: str) -> list[dict]:
        if len(ids) != len(set(ids)):
            raise UploadedMediaError("附件列表不能重复引用同一个文件。")
        output = []
        for attachment_id in ids:
            record = self._record(attachment_id, principal=principal, session_id=session_id)
            path = self._path(attachment_id)
            if not path.is_file() or path.stat().st_size != record["size"]:
                raise UploadedMediaError("附件已不可用，请重新上传。", code="ATTACHMENT_UNAVAILABLE", status_code=409)
            output.append({**record, "path": str(path)})
        return output

    def get_path(self, attachment_id: str, *, principal: str, session_id: str) -> Path:
        return Path(self.resolve([attachment_id], principal=principal, session_id=session_id)[0]["path"])

    def list(self, *, principal: str, session_id: str, limit: int = 50, offset: int = 0) -> dict:
        if not 1 <= limit <= 100 or offset < 0:
            raise UploadedMediaError("附件分页参数无效。")
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM uploaded_media WHERE owner_principal=? AND session_id=? "
                              "ORDER BY created_at, id LIMIT ? OFFSET ?",
                              (principal, session_id, limit + 1, offset)).fetchall()
        return {"items": [self.public(dict(row)) for row in rows[:limit]], "has_more": len(rows) > limit}

    async def receive(self, file: Any, *, principal: str, session_id: str, idempotency_key: str,
                      before_publish: Callable[[], None] | None = None) -> dict:
        with self._upload_lock() as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            return await self._receive(file, principal=principal, session_id=session_id,
                                       idempotency_key=idempotency_key, before_publish=before_publish)

    async def _receive(self, file: Any, *, principal: str, session_id: str, idempotency_key: str,
                       before_publish: Callable[[], None] | None = None) -> dict:
        filename = str(file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        if (not filename or len(filename) > 255 or any(ord(char) < 32 for char in filename)
                or not principal or not session_id):
            raise UploadedMediaError("文件名称或所属会话无效。")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key.strip()) <= 200:
            raise UploadedMediaError("请提供有效的上传请求标识。", status_code=400)
        suffix = Path(filename).suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
            media_type, maximum = "image", validation.IMAGE_MAX_BYTES
        elif suffix in {".mp4", ".mov"}:
            media_type, maximum = "video", validation.VIDEO_MAX_BYTES
        else:
            raise UploadedMediaError("仅支持 JPG、PNG、WebP、MP4 和 MOV 文件。")
        key = idempotency_key.strip()
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, prefix=".upload-", delete=False) as target:
                temp_path = Path(target.name)
                digest = hashlib.sha256()
                size = 0
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > maximum:
                        raise UploadedMediaError("文件超过上传大小限制。", code="ATTACHMENT_TOO_LARGE", status_code=413)
                    await _disk(target.write, chunk)
                    digest.update(chunk)
                await _disk(_flush, target)
            if not size:
                raise UploadedMediaError("不能上传空文件。")
            sha256 = digest.hexdigest()
            # A retry still hashes its received bytes; it cannot select an older upload
            # merely by presenting the same key with different data.
            previous = await _disk(self._previous, principal, session_id, key)
            if previous is not None:
                return await _disk(self._replay, previous, filename, media_type, size, sha256)
            try:
                content_type = await validation.validate(temp_path, media_type)
            except validation.ValidationUnavailable as exc:
                raise UploadedMediaError(str(exc), code="ATTACHMENT_VALIDATION_UNAVAILABLE", status_code=503) from exc
            except validation.InvalidMedia as exc:
                raise UploadedMediaError(str(exc)) from exc
            record = dict(id=f"attachment:{uuid4().hex}", owner_principal=principal, session_id=session_id,
                          idempotency_key=key, filename=filename, media_type=media_type, content_type=content_type,
                          size=size, sha256=sha256, status="ready", created_at=datetime.now(timezone.utc).isoformat())
            return await _disk(self._publish, record, temp_path, before_publish)
        except OSError as exc:
            raise UploadedMediaError("附件存储暂时不可用，请重试。", code="ATTACHMENT_STORAGE_UNAVAILABLE", status_code=503) from exc
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _previous(self, principal: str, session_id: str, key: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM uploaded_media WHERE owner_principal=? AND session_id=? AND idempotency_key=?",
                             (principal, session_id, key)).fetchone()
        return dict(row) if row is not None else None

    def _publish(self, record: dict, temp_path: Path, before_publish: Callable[[], None] | None = None) -> dict:
        final_path = self._path(record["id"])
        published = False
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if before_publish is not None:
                    before_publish()
                previous = db.execute("SELECT * FROM uploaded_media WHERE owner_principal=? AND session_id=? AND idempotency_key=?",
                                      (record["owner_principal"], record["session_id"], record["idempotency_key"])).fetchone()
                if previous is not None:
                    return self._replay(dict(previous), record["filename"], record["media_type"], record["size"], record["sha256"])
                os.replace(temp_path, final_path)
                published = True
                directory_fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                columns = tuple(record)
                db.execute(f"INSERT INTO uploaded_media ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                           tuple(record.values()))
        except BaseException:
            if published:
                final_path.unlink(missing_ok=True)
            raise
        return record

    def _replay(self, previous: dict, filename: str, media_type: str, size: int, sha256: str) -> dict:
        if any(previous[key] != value for key, value in (
            ("filename", filename), ("media_type", media_type), ("size", size), ("sha256", sha256))):
            raise UploadedMediaError("该上传请求标识已用于不同文件。", code="ATTACHMENT_UPLOAD_CONFLICT", status_code=409)
        self.get_path(previous["id"], principal=previous["owner_principal"], session_id=previous["session_id"])
        return previous
