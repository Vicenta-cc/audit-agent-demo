"""Primary-image decoding uses real encoded containers, without a global plugin."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pillow_heif
from PIL import Image
import pytest

from backend.audit_agent.comment_media import BACKGROUND
from test_comment_media_decode import BUDGET, prepare


def write_heic(path, *, primary=0, orientation=None, transparent=False):
    first = Image.new('RGB', (24, 40), 'red')
    container = pillow_heif.from_pillow(first)
    if orientation:
        # Encode a container transform instead of pre-rotating pixels.
        exif = Image.Exif()
        exif[274] = orientation
        container.info['exif'] = exif.tobytes()
    if primary:
        container.add_from_pillow(Image.new('RGB', (48, 32), 'blue'))
    if transparent:
        container = pillow_heif.from_pillow(Image.new('RGBA', (24, 40), (255, 0, 0, 0)))
    container.save(path, primary_index=primary, quality=100)
    return path


@pytest.mark.parametrize('primary', [0, 1])
def test_only_actual_primary_is_decoded(tmp_path, monkeypatch, primary):
    source = write_heic(tmp_path / 'misleading.gif', primary=primary)
    Image.init()
    plugins = dict(Image.OPEN)
    calls = []
    original = pillow_heif.HeifImage.to_pillow
    def tracked(image):
        calls.append(image.size)
        return original(image)
    monkeypatch.setattr(pillow_heif.HeifImage, 'to_pillow', tracked)
    result = prepare(source, tmp_path)
    size = (48, 32) if primary else (24, 40)
    assert calls == [size]
    assert result['primary_image_index'] == primary
    assert result['source_image_count'] == primary + 1
    assert result['coverage'] == 'primary_image' and result['kind'] == 'static'
    assert result['frames'] == [dict(frame_id='primary', source_index=primary,
                                    timestamp=None, time_label='HEIC 静态主图')]
    assert result['input_hash'] == sha256(Path(result['path']).read_bytes()).hexdigest()
    with Image.open(result['path']) as image:
        assert image.size == size and image.mode == 'RGB'
        pixel = image.getpixel((10, 10))
        assert pixel[2 if primary else 0] > 230
    assert Image.OPEN == plugins


def test_orientation_applied_once(tmp_path):
    source = write_heic(tmp_path / 'rotated.heic', orientation=6)
    result = prepare(source, tmp_path)
    with Image.open(result['path']) as image:
        assert image.size == (40, 24)
        assert image.getexif().get(274, 1) == 1


def test_heic_transparency(tmp_path):
    source = write_heic(tmp_path / 'alpha.heic', transparent=True)
    result = prepare(source, tmp_path)
    with Image.open(result['path']) as image:
        assert all(abs(a-b) < 4 for a, b in zip(image.getpixel((10, 10)), BACKGROUND))


def test_budget_checked_before_primary_decode(tmp_path, monkeypatch):
    source = write_heic(tmp_path / 'large.heic')
    monkeypatch.setattr(pillow_heif.HeifImage, 'to_pillow', lambda _: pytest.fail('decoded before size check'))
    with pytest.raises(ValueError, match='frame_pixel_budget'):
        prepare(source, tmp_path, replace(BUDGET, max_pixels=1))
    assert not list((tmp_path / 'out').glob('*.jpg'))


@pytest.mark.parametrize('limits', [dict(max_total_pixels=1), dict(max_output_bytes=1)])
def test_heic_budget_failure_no_publication(tmp_path, limits):
    source = write_heic(tmp_path / 'source.heic')
    with pytest.raises(ValueError):
        prepare(source, tmp_path, replace(BUDGET, **limits))
    assert not list((tmp_path / 'out').glob('*.jpg'))


def test_damaged_heic_does_not_publish(tmp_path):
    source = write_heic(tmp_path / 'broken.heic')
    source.write_bytes(source.read_bytes()[:60])
    with pytest.raises((ValueError, OSError)):
        prepare(source, tmp_path)
    assert not list((tmp_path / 'out').glob('*.jpg'))


@pytest.mark.parametrize('error', [InterruptedError('cancelled'), OSError(5, 'I/O failure')])
def test_heic_control_errors_propagate(tmp_path, monkeypatch, error):
    source = write_heic(tmp_path / 'source.heic')
    def fail(_):
        raise error
    monkeypatch.setattr(pillow_heif.HeifImage, 'to_pillow', fail)
    with pytest.raises(type(error)) as caught:
        prepare(source, tmp_path)
    assert caught.value is error
