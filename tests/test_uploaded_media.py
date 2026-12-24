"""Real private upload storage, bounded decoding and HTTP transport contracts."""
import asyncio
from io import BytesIO
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from starlette.datastructures import UploadFile

from backend.api.attachments import create_attachment_router
from backend.investigation_creation.errors import PrincipalAccessDeniedError
from backend.investigation_creation.principal import Principal
from backend.uploaded_media import UploadedMediaError, UploadedMediaStore
from backend.uploaded_media import validation


def png(color="red"):
    stream = BytesIO()
    Image.new("RGB", (12, 8), color).save(stream, format="PNG")
    return stream.getvalue()


@pytest.fixture
def assets(tmp_path):
    return UploadedMediaStore(tmp_path / "creation.sqlite3", tmp_path / "attachments")


def upload(assets, data=None, name="picture.png", key="upload-1", owner="alice", session="chat-1"):
    file = UploadFile(BytesIO(png() if data is None else data), filename=name)
    return asyncio.run(assets.receive(file, principal=owner, session_id=session, idempotency_key=key))


def rows(assets):
    with sqlite3.connect(assets.db_path) as db:
        return db.execute("SELECT count(*) FROM uploaded_media").fetchone()[0]


def test_receive_reopen_scope_and_private_projection(assets):
    record = upload(assets)
    public = assets.public(record)
    assert public["content_type"] == "image/png"
    assert public["media_type"] == "image"
    assert public["size"] == len(png())
    assert set(public) == {"id", "filename", "media_type", "content_type", "size", "sha256", "status", "created_at"}
    restored = UploadedMediaStore(assets.db_path, assets.root)
    assert restored.get_path(record["id"], principal="alice", session_id="chat-1").read_bytes() == png()
    for owner, session in [("bob", "chat-1"), ("alice", "chat-2")]:
        with pytest.raises(UploadedMediaError) as error:
            restored.resolve([record["id"]], principal=owner, session_id=session)
        assert error.value.status_code == 404
    assert restored.list(principal="bob", session_id="chat-1")["items"] == []


def test_retries_validate_bytes_and_names_without_content_deduplication(assets):
    first = upload(assets)
    assert upload(assets) == first
    with pytest.raises(UploadedMediaError) as error:
        upload(assets, data=png("blue"))
    assert error.value.status_code == 409
    with pytest.raises(UploadedMediaError):
        upload(assets, name="other.png")
    same_content = upload(assets, key="upload-2")
    same_name = upload(assets, data=png("blue"), key="upload-3")
    assert len({first["id"], same_content["id"], same_name["id"]}) == 3
    assert first["sha256"] == same_content["sha256"]
    assert rows(assets) == 3
    listing = assets.list(principal="alice", session_id="chat-1", limit=2)
    assert len(listing["items"]) == 2 and listing["has_more"]
    assert not list(assets.root.glob(".upload-*"))


def test_concurrent_retries_publish_one_asset(assets):
    async def run():
        return await asyncio.gather(*[
            assets.receive(UploadFile(BytesIO(png()), filename="same.png"),
                           principal="alice", session_id="chat-1", idempotency_key="same")
            for _ in range(4)
        ])
    records = asyncio.run(run())
    assert len({record["id"] for record in records}) == 1
    assert rows(assets) == 1
    assert len(list(assets.root.iterdir())) == 1


@pytest.mark.parametrize("data,name", [(b"", "x.png"), (b"broken", "x.jpg"), (b"#EXTM3U\n", "x.mp4"),
                                         (b"hello", "x.txt"), (png(), "x\x00.png")])
def test_invalid_files_never_become_ready(assets, data, name):
    with pytest.raises(UploadedMediaError):
        upload(assets, data=data, name=name)
    assert rows(assets) == 0
    assert list(assets.root.iterdir()) == []


def test_actual_bytes_limit_even_without_declared_size(assets, monkeypatch):
    monkeypatch.setattr(validation, "IMAGE_MAX_BYTES", len(png()) - 1)
    with pytest.raises(UploadedMediaError) as error:
        upload(assets)
    assert error.value.status_code == 413
    assert rows(assets) == 0 and list(assets.root.iterdir()) == []


def test_session_rechecked_inside_publish_fence(assets):
    def deleted():
        raise PrincipalAccessDeniedError("session deleted")
    with pytest.raises(PrincipalAccessDeniedError):
        asyncio.run(assets.receive(UploadFile(BytesIO(png()), filename="picture.png"),
            principal="alice", session_id="chat-1", idempotency_key="one", before_publish=deleted))
    assert rows(assets) == 0 and list(assets.root.iterdir()) == []


def test_pixel_limit_checked_before_decode(tmp_path, monkeypatch):
    path = tmp_path / "image.png"
    path.write_bytes(png())
    monkeypatch.setattr(validation, "IMAGE_MAX_PIXELS", 50)
    with pytest.raises(ValueError, match="pixel limit"):
        validation._decode_image(path)


def test_animated_image_is_not_silently_reduced_to_first_frame(tmp_path):
    path = tmp_path / "animated.webp"
    Image.new("RGB", (8, 8), "red").save(path, save_all=True,
        append_images=[Image.new("RGB", (8, 8), "blue")], duration=100, loop=0, format="WEBP")
    with pytest.raises(ValueError, match="animated"):
        validation._decode_image(path)


def test_failed_or_cancelled_validation_removes_temp_files(assets, monkeypatch):
    async def cancelled(*args):
        raise asyncio.CancelledError()
    monkeypatch.setattr(validation, "validate", cancelled)
    with pytest.raises(asyncio.CancelledError):
        upload(assets)
    assert rows(assets) == 0 and list(assets.root.iterdir()) == []


def test_validation_timeout_kills_process_and_releases_capacity(tmp_path, monkeypatch):
    original = asyncio.create_subprocess_exec
    processes = []

    async def sleeper(*args, **kwargs):
        process = await original(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", sleeper)
    monkeypatch.setattr(validation, "IMAGE_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(validation.InvalidMedia, match="超时"):
        asyncio.run(validation.validate(tmp_path / "dummy", "image"))
    assert processes[0].returncode is not None
    assert validation._validation_slots.acquire(blocking=False)
    assert validation._validation_slots.acquire(blocking=False)
    validation._validation_slots.release()
    validation._validation_slots.release()


def test_real_validation_cancel_kills_child_and_releases_slot(tmp_path, monkeypatch):
    original = asyncio.create_subprocess_exec
    processes = []

    async def sleeper(*args, **kwargs):
        process = await original(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        processes.append(process)
        return process

    async def run():
        task = asyncio.create_task(validation.validate(tmp_path / "dummy", "image"))
        while not processes:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(asyncio, "create_subprocess_exec", sleeper)
    asyncio.run(run())
    assert processes[0].returncode is not None
    assert validation._validation_slots.acquire(blocking=False)
    validation._validation_slots.release()


def test_validation_capacity_is_two_processes(tmp_path, monkeypatch):
    original = asyncio.create_subprocess_exec
    processes = []
    maximum = 0

    async def decoder(*args, **kwargs):
        nonlocal maximum
        process = await original(sys.executable, "-c",
            'import time; time.sleep(0.15); print(\'{"content_type":"image/png"}\')', **kwargs)
        processes.append(process)
        maximum = max(maximum, sum(p.returncode is None for p in processes))
        return process

    async def run():
        return await asyncio.gather(*(validation.validate(tmp_path / "dummy", "image") for _ in range(5)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", decoder)
    assert asyncio.run(run()) == ["image/png"] * 5
    assert maximum == 2


def test_paths_do_not_accept_symlinks_or_client_paths(assets, tmp_path):
    record = upload(assets)
    stored = assets.get_path(record["id"], principal="alice", session_id="chat-1")
    outside = tmp_path / "outside.png"
    outside.write_bytes(png())
    stored.unlink()
    stored.symlink_to(outside)
    with pytest.raises(UploadedMediaError):
        assets.resolve([record["id"]], principal="alice", session_id="chat-1")
    with pytest.raises(UploadedMediaError):
        assets.get_path("../../outside.png", principal="alice", session_id="chat-1")


@pytest.fixture
def client(assets):
    principal = Principal("alice")
    def get_session(session_id, *, principal):
        if principal.id != "alice" or session_id != "chat-1":
            raise PrincipalAccessDeniedError("not found")
        return SimpleNamespace(status="active")
    service = SimpleNamespace(get_session=get_session,
        tool_service=SimpleNamespace(application_service=SimpleNamespace(attachments=assets)))
    app = FastAPI()
    app.include_router(create_attachment_router(service, lambda: principal))
    with TestClient(app) as client:
        yield client


def test_http_upload_list_range_and_scope(client):
    url = "/api/investigation-workspaces/chat-1/attachments"
    response = client.post(url, files={"file": ("photo.png", png(), "image/png")}, headers={"Idempotency-Key": "one"})
    assert response.status_code == 200, response.text
    item = response.json()["attachment"]
    assert client.get(url).json()["items"] == [item]
    preview = client.get(url + "/" + item["id"])
    assert preview.status_code == 200 and preview.content == png()
    assert preview.headers["content-type"] == "image/png"
    ranged = client.get(url + "/" + item["id"], headers={"Range": "bytes=0-7"})
    assert ranged.status_code == 206 and ranged.content == png()[:8]
    assert client.get(url.replace("chat-1", "chat-2") + "/" + item["id"]).status_code == 404
    assert client.post(url, files={"file": ("photo.png", png())}).status_code == 422


def test_http_body_limit_without_content_length(client, monkeypatch):
    import backend.api.attachments as transport
    monkeypatch.setattr(transport, "VIDEO_MAX_BYTES", 1)
    body = b"--test\r\nContent-Disposition: form-data; name=\"file\"; filename=\"file.mov\"\r\n\r\n" + b"x" * 70000 + b"\r\n--test--\r\n"
    response = client.post("/api/investigation-workspaces/chat-1/attachments",
        content=iter([body[:1000], body[1000:]]),
        headers={"Content-Type": "multipart/form-data; boundary=test", "Idempotency-Key": "huge"})
    assert response.status_code == 413, response.text


def test_disconnect_during_validation_cancels_upload(client, assets, monkeypatch):
    async def slow_validation(*args):
        await asyncio.sleep(30)
    monkeypatch.setattr(validation, "validate", slow_validation)
    body = b'--test\r\nContent-Disposition: form-data; name="file"; filename="file.png"\r\n\r\n' + png() + b'\r\n--test--\r\n'
    path = "/api/investigation-workspaces/chat-1/attachments"
    scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
             "headers": [(b"content-type", b"multipart/form-data; boundary=test"),
                         (b"idempotency-key", b"disconnect")], "server": ("testserver", 80), "client": ("test", 1)}
    sent = False
    messages = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    asyncio.run(client.app(scope, receive, send))
    assert next(m["status"] for m in messages if m["type"] == "http.response.start") == 400
    assert rows(assets) == 0 and list(assets.root.iterdir()) == []


def test_real_small_video_upload(assets, tmp_path):
    try:
        ffmpeg = validation._ffmpeg()
    except validation.InvalidMedia:
        pytest.skip("ffmpeg is unavailable")
    path = tmp_path / "short.mp4"
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=16x16:d=0.1",
                    "-c:v", "mpeg4", "-y", str(path)], check=True)
    record = upload(assets, data=path.read_bytes(), name="short.mp4")
    assert record["media_type"] == "video" and record["content_type"] == "video/mp4"


def test_sqlite_wait_does_not_block_event_loop(assets, monkeypatch):
    original = assets._publish
    publishing = threading.Event()
    release = threading.Event()

    def slow_publish(*args):
        publishing.set()
        assert release.wait(timeout=3)
        return original(*args)

    async def run():
        task = asyncio.create_task(assets.receive(UploadFile(BytesIO(png()), filename="one.png"),
            principal="alice", session_id="chat-1", idempotency_key="one"))
        while not publishing.is_set():
            await asyncio.sleep(0.005)
        # This coroutine must run while the disk/SQLite worker is blocked.
        release.set()
        return await task

    monkeypatch.setattr(assets, "_publish", slow_publish)
    record = asyncio.run(run())
    assert assets.public(record)["status"] == "ready"


def test_cancellation_waits_for_atomic_publish_and_retry_reuses_receipt(assets, monkeypatch):
    original = assets._publish
    publishing = threading.Event()
    release = threading.Event()

    def slow_publish(*args):
        publishing.set()
        assert release.wait(timeout=3)
        return original(*args)

    async def run():
        task = asyncio.create_task(assets.receive(UploadFile(BytesIO(png()), filename="picture.png"),
            principal="alice", session_id="chat-1", idempotency_key="upload-1"))
        while not publishing.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(assets, "_publish", slow_publish)
    asyncio.run(run())
    assert rows(assets) == 1
    assert upload(assets)["status"] == "ready"
    assert rows(assets) == 1 and not list(assets.root.glob(".upload-*"))
