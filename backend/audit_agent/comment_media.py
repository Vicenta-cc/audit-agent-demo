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

from PIL import Image

from .video_processor import DemoFrameExtractor

REVISION = "comment-visual-time-nine-v1"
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
        if any(not math.isfinite(v) or v <= 0 for v in self.__dict__.values()):
            raise ValueError("Decode limits must be finite and positive")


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
    # Decode the immutable verified bytes, avoiding a source change between passes.
    from io import BytesIO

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
        image.load()
        check()

    durations = []
    with Image.open(BytesIO(data)) as image:
        if image.format not in {"PNG", "JPEG", "GIF", "WEBP"}:
            raise ValueError("unsupported_comment_media")
        index = 0
        while True:
            try:
                image.seek(index)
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
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".comment-media-", dir=output_dir) as temp:
        temp = Path(temp)
        frames = []
        with Image.open(BytesIO(data)) as image:
            for index in range(count):
                image.seek(index)
                load_frame(image, index)
                if index not in selected:
                    continue
                rgba = image.convert("RGBA")
                rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, BACKGROUND + (255,)), rgba).convert("RGB")
                path = temp / f"f{index:06d}.png"
                rgb.save(path)
                frames.append(dict(frame_id=f"f{index:06d}", source_index=index, path=str(path),
                                   timestamp=starts[index] / 1000 if reliable else None,
                                   time_label=f"{starts[index] / 1000:.3f}s" if reliable else f"frame {index}"))
        target = temp / "visual.jpg"
        if count == 1:
            with Image.open(frames[0]["path"]) as image:
                image.save(target, format="JPEG", quality=88)
        else:
            DemoFrameExtractor.create_contact_sheet(DemoFrameExtractor.__new__(DemoFrameExtractor), frames, target, columns=3, rows=3, strict=True)
        check()
        if target.stat().st_size > budget.max_output_bytes:
            raise ValueError("output_byte_budget")
        output_hash = sha256(target.read_bytes()).hexdigest()
        destination = output_dir / f"{output_hash}.jpg"
        os.replace(target, destination)
    return dict(path=str(destination), source_hash=expected_hash, input_hash=output_hash,
                revision=REVISION, source_frame_count=count,
                frames=[{k: v for k, v in frame.items() if k != "path"} for frame in frames],
                time_basis="duration" if reliable else "frame_index",
                coverage="all_frames" if len(selected) == count else "sampled",
                kind="static" if count == 1 else "animation")
