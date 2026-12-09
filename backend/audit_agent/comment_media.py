"""Local-only comment media preparation. No downloads, OCR, or model calls.

Limits are explicit caller-owned frozen inputs; production values require P0 validation.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Callable
import math
import os
import sys
from contextlib import contextmanager

from .analysis_errors import audit_storage_write

from PIL import Image

from .video_processor import DemoFrameExtractor

REVISION = "comment-visual-heic-primary-v2"
BACKGROUND = (248, 250, 252)


@dataclass(frozen=True)
class DecodeBudget:
    max_bytes: int
    max_pixels: int
    max_total_pixels: int  # Includes both decoding passes.
    max_frames: int
    max_seconds: float
    max_output_bytes: int

    def __post_init__(self):
        integers = (self.max_bytes, self.max_pixels, self.max_total_pixels, self.max_frames, self.max_output_bytes)
        if any(type(v) is not int or v <= 0 for v in integers):
            raise ValueError("Byte, pixel and frame limits must be positive integers")
        if type(self.max_seconds) not in (int, float) or not math.isfinite(self.max_seconds) or self.max_seconds <= 0:
            raise ValueError("Decode limits must be finite and positive")


def _validate_animation_container(data: bytes, check: Callable[[], None]) -> None:
    """Check framing which Pillow may tolerate as EOF; decoding remains Pillow's job."""
    if data.startswith((b"GIF87a", b"GIF89a")):
        position = 0

        def take(size):
            nonlocal position
            check()
            if position + size > len(data):
                raise ValueError("truncated_gif_container")
            result = data[position:position + size]
            position += size
            return result

        def blocks():
            while True:
                size = take(1)[0]
                if not size:
                    return
                take(size)

        header = take(13)
        if header[10] & 128:
            take(3 * (2 ** ((header[10] & 7) + 1)))
        while True:
            marker = take(1)[0]
            if marker == 0x3B:
                if position != len(data):
                    raise ValueError("gif_trailing_data")
                return
            if marker == 0x21:
                take(1)  # Extension label, followed by size-prefixed sub-blocks.
                blocks()
            elif marker == 0x2C:
                descriptor = take(9)
                if descriptor[8] & 128:
                    take(3 * (2 ** ((descriptor[8] & 7) + 1)))
                take(1)  # LZW minimum code size; decoder validates the data.
                blocks()
            else:
                raise ValueError("invalid_gif_block")
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        if len(data) < 12 or int.from_bytes(data[4:8], "little") + 8 != len(data):
            raise ValueError("truncated_webp_container")
        position = 12
        while position < len(data):
            check()
            if position + 8 > len(data):
                raise ValueError("truncated_webp_chunk")
            size = int.from_bytes(data[position + 4:position + 8], "little")
            position += 8 + size + (size % 2)
            if position > len(data):
                raise ValueError("truncated_webp_chunk")


@contextmanager
def _preparation_directory(output_dir):
    with audit_storage_write():
        output_dir.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(prefix=".comment-media-", dir=output_dir)
    try:
        yield temporary.name
    finally:
        primary_error = sys.exc_info()[1]
        try:
            with audit_storage_write():
                temporary.cleanup()
        except Exception:
            if primary_error is None:
                raise


def _publish_visual(target, output_dir, budget, check):
    check()
    with audit_storage_write():
        if target.stat().st_size > budget.max_output_bytes:
            raise ValueError("output_byte_budget")
        output_hash = sha256(target.read_bytes()).hexdigest()
        destination = output_dir / f"{output_hash}.jpg"
        os.replace(target, destination)
    return destination, output_hash


def _prepare_heic_primary(data, output_dir, budget, check, expected_hash):
    import pillow_heif

    # open_heif reads container metadata lazily; read_heif would decode all images.
    # Neither call registers a Pillow plugin or changes other media consumers.
    check()
    try:
        container = pillow_heif.open_heif(data, convert_hdr_to_8bit=True)
        primary_index = container.primary_index
        primary = container[primary_index]
    except (EOFError, SyntaxError, RuntimeError, IndexError) as exc:
        raise ValueError("invalid_heic_primary") from exc
    check()

    def check_size(size):
        pixels = size[0] * size[1]
        if min(size) <= 0 or pixels > budget.max_pixels:
            raise ValueError("frame_pixel_budget")
        if pixels > budget.max_total_pixels:
            raise ValueError("decoded_pixel_budget")

    # Check advertised dimensions before allocating decoded pixels, and check the
    # actual result again. The clock checks are cooperative, not a native timeout.
    check_size(primary.size)
    try:
        image = primary.to_pillow()
    except (EOFError, SyntaxError, RuntimeError, IndexError) as exc:
        raise ValueError("invalid_heic_primary") from exc
    with image:
        check()
        check_size(image.size)
        # libheif applies the container's orientation; to_pillow resets its EXIF
        # orientation. Do not rotate a second time or decode auxiliary images.
        rgba = image.convert("RGBA")
        rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, BACKGROUND + (255,)), rgba).convert("RGB")
        with _preparation_directory(output_dir) as temp:
            target = Path(temp) / "visual.jpg"
            with audit_storage_write():
                rgb.save(target, format="JPEG", quality=88)
            destination, output_hash = _publish_visual(target, output_dir, budget, check)
    return dict(path=str(destination), source_hash=expected_hash, input_hash=output_hash,
                revision=REVISION, kind="static", coverage="primary_image",
                source_format="HEIC", primary_image_index=primary_index,
                source_image_count=len(container), source_frame_count=None,
                time_basis="primary_image",
                frames=[dict(frame_id="primary", source_index=primary_index,
                             timestamp=None, time_label="HEIC 静态主图")])


def prepare_comment_media(source: Path, output_dir: Path, *, budget: DecodeBudget,
                          check_active: Callable[[], None], expected_hash: str) -> dict:
    """Prepare one validated local resource; callback exceptions propagate unchanged.

    Pillow restores animation disposal/compositing during sequential seek/load.
    Only selected frames are retained. No partial output is published on failure.
    """
    started = monotonic()
    total_pixels = 0

    def check():
        check_active()
        if monotonic() - started > budget.max_seconds:
            raise ValueError("decode_time_budget")

    check()
    source = Path(source)
    if not source.is_file() or source.stat().st_size > budget.max_bytes:
        raise ValueError("source_byte_budget")
    with source.open("rb") as stream:
        data = stream.read(budget.max_bytes + 1)
    if len(data) > budget.max_bytes or sha256(data).hexdigest() != expected_hash:
        raise ValueError("source_hash_mismatch")
    if data[4:8] == b"ftyp":
        import pillow_heif
        if pillow_heif.get_file_mimetype(data) in {"image/heic", "image/heic-sequence", "image/heif", "image/heif-sequence"}:
            return _prepare_heic_primary(data, output_dir, budget, check, expected_hash)
    _validate_animation_container(data, check)
    # Decode the immutable verified bytes, avoiding a source change between passes.
    from io import BytesIO

    def decode(operation, *args):
        try:
            return operation(*args)
        except Image.DecompressionBombError as exc:
            # Pillow may reject dimensions on open, seek, or load before our
            # own frame budget runs (including a malformed later GIF frame).
            # Keep this an attachment decode failure, not a task failure.
            raise ValueError("frame_pixel_budget") from exc
        except SyntaxError as exc:
            # Pillow also uses SyntaxError for malformed image chunks. Only
            # normalize parser calls; execution checks remain outside this boundary.
            raise ValueError("invalid_image_data") from exc

    def load_frame(image, index):
        nonlocal total_pixels
        check()
        if index >= budget.max_frames:
            raise ValueError("source_frame_budget")
        pixels = image.width * image.height
        if pixels > budget.max_pixels:
            raise ValueError("frame_pixel_budget")
        total_pixels += pixels
        if total_pixels > budget.max_total_pixels:
            raise ValueError("decoded_pixel_budget")
        decode(image.load)
        check()

    durations = []
    with decode(Image.open, BytesIO(data)) as image:
        if image.format not in {"PNG", "JPEG", "GIF", "WEBP"}:
            raise ValueError("unsupported_comment_media")
        index = 0
        while True:
            try:
                decode(image.seek, index)
            except EOFError:
                break
            load_frame(image, index)
            duration = image.info.get("duration")
            durations.append(float(duration) if isinstance(duration, (float, int)) and math.isfinite(duration) and duration > 0 else None)
            index += 1
    count = len(durations)
    if not count:
        raise ValueError("empty_media")
    reliable = all(d is not None for d in durations)
    starts = [0.0]
    for d in durations:
        starts.append(starts[-1] + (d or 0))
    if count <= 9:
        selected = list(range(count))
    elif reliable:
        selected = sorted({0, count - 1, *(min(count - 1, bisect_right(starts, starts[-1] * i / 8) - 1) for i in range(1, 8))})
    else:
        selected = sorted({round((count - 1) * i / 8) for i in range(9)})
    with _preparation_directory(output_dir) as temp:
        temp = Path(temp)
        frames = []
        with decode(Image.open, BytesIO(data)) as image:
            for index in range(count):
                decode(image.seek, index)
                load_frame(image, index)
                if index not in selected:
                    continue
                rgba = image.convert("RGBA")
                rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, BACKGROUND + (255,)), rgba).convert("RGB")
                path = temp / f"f{index:06d}.png"
                with audit_storage_write():
                    rgb.save(path)
                frames.append(dict(frame_id=f"f{index:06d}", source_index=index, path=str(path),
                                   timestamp=starts[index] / 1000 if reliable else None,
                                   time_label=f"{starts[index] / 1000:.3f}s" if reliable else f"frame {index}"))
        target = temp / "visual.jpg"
        if count == 1:
            with Image.open(frames[0]["path"]) as image:
                with audit_storage_write():
                    image.save(target, format="JPEG", quality=88)
        else:
            with audit_storage_write():
                DemoFrameExtractor.create_contact_sheet(DemoFrameExtractor.__new__(DemoFrameExtractor), frames, target, columns=3, rows=3, strict=True)
        destination, output_hash = _publish_visual(target, output_dir, budget, check)
    return dict(path=str(destination), source_hash=expected_hash, input_hash=output_hash,
                revision=REVISION, source_frame_count=count,
                frames=[{k: v for k, v in frame.items() if k != "path"} for frame in frames],
                time_basis="duration" if reliable else "frame_index",
                coverage="all_frames" if len(selected) == count else "sampled",
                kind="static" if count == 1 else "animation")
