"""Crash recovery and decoder infrastructure failures exercise real boundaries."""
import asyncio
from io import BytesIO
import subprocess
import sys

import pytest
from starlette.datastructures import UploadFile

from backend.uploaded_media import UploadedMediaStore, UploadedMediaError, validation
from test_uploaded_media import png, upload, assets


@pytest.mark.parametrize('phase', ['temporary', 'renamed'])
def test_crashed_upload_reconciled_without_removing_ready_asset(assets, tmp_path, phase):
    ready = upload(assets)
    source = tmp_path / 'source.png'
    source.write_bytes(png())
    script = '''
import asyncio, os, sys
from pathlib import Path
from starlette.datastructures import UploadFile
from backend.uploaded_media import UploadedMediaStore, validation
store = UploadedMediaStore(Path(sys.argv[1]), Path(sys.argv[2]))
if sys.argv[4] == 'temporary':
    async def crash(*args): os._exit(17)
    validation.validate = crash
else:
    replace = os.replace
    def crash(*args):
        replace(*args)
        os._exit(17)
    os.replace = crash
with open(sys.argv[3], 'rb') as source:
    asyncio.run(store.receive(UploadFile(source, filename='file.png'), principal='alice', session_id='chat-1', idempotency_key='crash'))
'''
    result = subprocess.run([sys.executable, '-c', script, str(assets.db_path), str(assets.root), str(source), phase])
    assert result.returncode == 17
    assert len(list(assets.root.iterdir())) == 2
    restored = UploadedMediaStore(assets.db_path, assets.root)
    assert len(list(restored.root.iterdir())) == 1
    assert restored.get_path(ready['id'], principal='alice', session_id='chat-1').read_bytes() == png()


def test_reopening_during_live_upload_preserves_temporary_bytes(assets, monkeypatch):
    original = validation.validate
    async def validate(path, kind):
        restored = await asyncio.to_thread(UploadedMediaStore, assets.db_path, assets.root)
        assert path.exists() and path.read_bytes() == png()
        assert restored.list(principal='alice', session_id='chat-1')['items'] == []
        return await original(path, kind)
    monkeypatch.setattr(validation, 'validate', validate)
    assert upload(assets)['status'] == 'ready'


@pytest.mark.parametrize("decoder", ["#!/does-not-exist/interpreter\n", "not executable format"] )
def test_broken_decoder_is_service_failure_with_private_diagnostic(assets, tmp_path, monkeypatch, caplog, decoder):
    broken = tmp_path / 'private-decoder'
    broken.write_text(decoder)
    broken.chmod(0o700)
    monkeypatch.setattr(validation, '_ffmpeg', lambda: str(broken))
    with pytest.raises(UploadedMediaError) as failure:
        upload(assets, data=b'video', name='file.mp4')
    assert failure.value.status_code == 503
    assert failure.value.code == 'ATTACHMENT_VALIDATION_UNAVAILABLE'
    assert str(broken) not in str(failure.value)
    assert 'video decoder failed to start' in caplog.text
    assert not list(assets.root.iterdir())


def test_missing_decoder_returns_retryable_error(assets, monkeypatch):
    def missing():
        raise validation.ValidationUnavailable('视频验证服务不可用，请稍后重试。')
    monkeypatch.setattr(validation, '_ffmpeg', missing)
    with pytest.raises(UploadedMediaError) as failure:
        upload(assets, data=b'video', name='file.mp4')
    assert failure.value.status_code == 503


@pytest.mark.parametrize('script', ["raise SystemExit(2)", "print('invalid-json')", "print('{\"content_type\": []}')"])
def test_unexpected_child_failure_not_attributed_to_media(assets, monkeypatch, script):
    original = asyncio.create_subprocess_exec
    async def failed(*args, **kwargs):
        return await original(sys.executable, '-c', script, **kwargs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', failed)
    with pytest.raises(UploadedMediaError) as failure:
        upload(assets)
    assert failure.value.status_code == 503


def test_explicit_broken_decoder_configuration_does_not_fall_back(monkeypatch):
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'ffmpeg_path', '/missing/private/ffmpeg')
    monkeypatch.setattr(validation.shutil, 'which', lambda value: '/valid/system/ffmpeg' if value == 'ffmpeg' else None)
    with pytest.raises(validation.ValidationUnavailable):
        validation._ffmpeg()


def test_corrupt_png_crc_is_invalid_media(assets):
    corrupted = bytearray(png())
    corrupted[-5] ^= 1
    with pytest.raises(UploadedMediaError) as failure:
        upload(assets, data=bytes(corrupted))
    assert failure.value.status_code == 422
    assert failure.value.code == 'ATTACHMENT_INVALID'
