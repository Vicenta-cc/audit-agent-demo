"""Bounded media decoding, isolated from the API event loop and address space."""
from __future__ import annotations

import asyncio
import json
import logging
import traceback
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading


IMAGE_MAX_BYTES = 50 * 1024 * 1024
VIDEO_MAX_BYTES = 1024 * 1024 * 1024
IMAGE_MAX_PIXELS = 40_000_000
IMAGE_TIMEOUT_SECONDS = 30
VIDEO_TIMEOUT_SECONDS = 300
_validation_slots = threading.BoundedSemaphore(2)


class InvalidMedia(ValueError):
    pass


class ValidationUnavailable(InvalidMedia):
    """Decoder infrastructure failure, never attributed to user media."""


logger = logging.getLogger(__name__)


def _diagnostic(stream):
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell() - 4096))
    return stream.read().decode("utf-8", errors="replace")


def _ffmpeg() -> str:
    from backend.audit_agent.config import settings

    configured = settings.ffmpeg_path
    candidates = (configured,) if configured else ("ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg")
    for candidate in candidates:
        if candidate and (found := shutil.which(candidate)):
            return found
    logger.error("Media validation ffmpeg executable unavailable (configured=%r)", str(configured)[:500])
    raise ValidationUnavailable("视频验证服务不可用，请稍后重试。")


async def validate(path: Path, media_type: str) -> str:
    """Return a verified MIME type; never expose decoder output or local paths."""
    if media_type not in {"image", "video"}:
        raise InvalidMedia("不支持的媒体类型。")
    # A thread semaphore also bounds independent event loops in one API process.
    # Nonblocking acquisition avoids leaking a slot when a waiting task is cancelled.
    while not _validation_slots.acquire(blocking=False):
        await asyncio.sleep(0.05)
    process = None
    diagnostics = None
    try:
        diagnostics = tempfile.TemporaryFile()
        command = [sys.executable, "-I", str(Path(__file__).resolve()), str(path), media_type]
        if media_type == "video":
            command.append(_ffmpeg())
        starting = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=diagnostics,
            start_new_session=True,
        ))
        try:
            process = await asyncio.shield(starting)
        except asyncio.CancelledError:
            process = await starting
            raise
        timeout = IMAGE_TIMEOUT_SECONDS if media_type == "image" else VIDEO_TIMEOUT_SECONDS
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError as exc:
            raise InvalidMedia("媒体解码验证超时，请缩短视频或使用较小的文件。") from exc
        if process.returncode:
            logger.warning("Media validation child exited %s: %r", process.returncode, _diagnostic(diagnostics))
            if process.returncode != 1:
                raise ValidationUnavailable("媒体验证服务暂时不可用，请稍后重试。")
            raise InvalidMedia("文件损坏、格式不受支持或超过媒体解码限制。")
        try:
            result = json.loads(stdout)
            content_type = result["content_type"]
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("Media validation protocol failure: %r", stdout[:4096])
            raise ValidationUnavailable("媒体验证服务暂时不可用，请稍后重试。") from exc
        allowed = {"image/jpeg", "image/png", "image/webp"} if media_type == "image" else {"video/mp4", "video/quicktime"}
        if not isinstance(content_type, str) or content_type not in allowed:
            raise ValidationUnavailable("媒体验证服务暂时不可用，请稍后重试。")
        return content_type
    except OSError as exc:
        logger.exception("Unable to start media validation process")
        raise ValidationUnavailable("媒体验证服务暂时不可用，请稍后重试。") from exc
    finally:
        if process is not None and process.returncode is None:
            # The decoder's ffmpeg child shares its process group.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await asyncio.shield(process.wait())
        if diagnostics is not None:
            diagnostics.close()
        _validation_slots.release()


def _decode_image(path: Path) -> str:
    from PIL import Image

    with Image.open(path) as image:
        if image.format not in {"JPEG", "PNG", "WEBP"}:
            raise ValueError("unsupported format")
        if image.width * image.height > IMAGE_MAX_PIXELS:
            raise ValueError("pixel limit exceeded")
        # The analysis path handles still images; do not silently audit just one frame.
        if getattr(image, "n_frames", 1) != 1:
            raise ValueError("animated images are unsupported")
        content_type = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}[image.format]
        image.verify()
    with Image.open(path) as image:
        image.load()
    return content_type


def _decode_video(path: Path, ffmpeg: str) -> str:
    # Same self-contained MOV demuxer boundary as geographic_media.validate_media.
    # External data references, protocols and playlist autodetection stay disabled.
    with tempfile.TemporaryFile() as progress, tempfile.TemporaryFile() as diagnostics:
        try:
            result = subprocess.run(
                [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                 "-threads", "1", "-protocol_whitelist", "file,pipe", "-f", "mov",
                 "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(path),
                 "-map", "0:v:0", "-map", "0:a?", "-progress", "pipe:1", "-f", "null", "-"],
                stdout=progress, stderr=diagnostics, check=False,
            )
        except OSError as exc:
            raise ValidationUnavailable("video decoder failed to start") from exc
        progress.seek(0)
        frames = [int(line.split(b"=", 1)[1]) for line in progress if line.startswith(b"frame=")]
        if result.returncode:
            print(_diagnostic(diagnostics), file=sys.stderr)
        if result.returncode in {126, 127} or result.returncode < 0:
            raise RuntimeError("video decoder unavailable")
        if result.returncode or not frames or max(frames) < 1:
            raise ValueError("video decode failed")
    with path.open("rb") as source:
        header = source.read(32)
    return "video/quicktime" if header[8:12] == b"qt  " else "video/mp4"


def _main() -> None:
    # Linux address-space protection complements dimensions and the parent's timeout.
    if sys.platform.startswith("linux"):
        import resource
        budget = 2 * 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (budget, budget))
    path, media_type = Path(sys.argv[1]), sys.argv[2]
    content_type = _decode_image(path) if media_type == "image" else _decode_video(path, sys.argv[3])
    print(json.dumps({"content_type": content_type}))


if __name__ == "__main__":
    try:
        _main()
    except (ValidationUnavailable, FileNotFoundError, PermissionError):
        traceback.print_exc()
        sys.exit(2)
    except (ValueError, OSError, SyntaxError):
        traceback.print_exc()
        sys.exit(1)
    except Exception:
        traceback.print_exc()
        sys.exit(2)
