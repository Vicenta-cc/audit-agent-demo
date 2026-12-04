"""Hash-checked task-owned copies of confirmed upload assets."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import tempfile


class UploadMediaNotReady(ValueError):
    pass


_SUFFIXES = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp',
             'video/mp4': '.mp4', 'video/quicktime': '.mov'}


def archived_path(root: Path, asset: dict) -> Path:
    if not re.fullmatch(r'attachment:[0-9a-f]{32}', asset['id']):
        raise UploadMediaNotReady('上传附件标识无效')
    suffix = _SUFFIXES.get(asset['content_type'])
    if not suffix or asset['media_type'] not in {'image', 'video'}:
        raise UploadMediaNotReady('上传附件媒体类型无效')
    root = Path(root).absolute()
    path = root / 'assets' / asset['id'] / (asset['media_type'] + 's') / (asset['id'].split(':')[1] + suffix)
    if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
        raise UploadMediaNotReady('任务媒体路径不可用')
    if not path.resolve().is_relative_to(root.resolve()):
        raise UploadMediaNotReady('任务媒体路径不可用')
    return path


def _copy_verified(source, target, asset, stop):
    digest, size = hashlib.sha256(), 0
    while chunk := source.read(1024 * 1024):
        if stop():
            raise UploadMediaNotReady('上传媒体暂存已暂停')
        size += len(chunk)
        if size > asset["size"]:
            raise UploadMediaNotReady("上传媒体完整性校验失败")
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    if size != asset['size'] or digest.hexdigest() != asset['sha256']:
        raise UploadMediaNotReady('上传媒体完整性校验失败')


def stage_asset(root: Path, asset: dict, *, store=None, owner='', session_id='', stop=lambda: False) -> Path:
    """A published archive is authoritative on retries; never silently replace corruption."""
    path = archived_path(root, asset)
    temporary = None
    try:
        if path.exists():
            with path.open('rb') as source:
                _copy_verified(source, None, asset, stop)
            return path
        if store is None or not owner:
            raise UploadMediaNotReady('上传媒体来源不可用')
        record = store.resolve([asset['id']], principal=owner, session_id=session_id)[0]
        if any(record.get(key) != value for key, value in asset.items()):
            raise UploadMediaNotReady('上传媒体与冻结清单不一致')
        path.parent.mkdir(parents=True, exist_ok=True)
        with Path(record['path']).open('rb') as source, tempfile.NamedTemporaryFile(
                dir=path.parent, prefix='.stage-', delete=False) as target:
            temporary = Path(target.name)
            _copy_verified(source, target, asset, stop)
            target.flush()
            os.fsync(target.fileno())
        if stop():
            raise UploadMediaNotReady('上传媒体暂存已暂停')
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return path
    except UploadMediaNotReady:
        raise
    except (OSError, ValueError) as exc:
        raise UploadMediaNotReady('上传媒体缺失或不可读取') from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
