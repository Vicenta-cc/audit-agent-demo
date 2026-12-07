from hashlib import sha256
from dataclasses import replace
import pytest
from PIL import Image
from backend.audit_agent.comment_media import DecodeBudget, prepare_comment_media
from backend.audit_agent.video_processor import DemoFrameExtractor

# Local test candidates, not validated production capacity.
BUDGET = DecodeBudget(1000000, 100000, 5000000, 500, 10, 1000000)


def prepare(source, tmp_path, budget=BUDGET, check=lambda: None):
    return prepare_comment_media(source, tmp_path / 'out', budget=budget,
                                 check_active=check, expected_hash=sha256(source.read_bytes()).hexdigest())


def test_static_content_and_transparency(tmp_path):
    source = tmp_path / 'misleading.gif'
    Image.new('RGBA', (20, 20), (255, 0, 0, 0)).save(source, format='PNG')
    result = prepare(source, tmp_path)
    assert result['kind'] == 'static'
    with Image.open(result['path']) as im:
        assert all(abs(a-b) <= 2 for a,b in zip(im.getpixel((10,10)), (248,250,252)))


@pytest.mark.parametrize('fmt', ['GIF', 'WEBP'])
def test_two_frames_and_fractional_time(tmp_path, fmt):
    source = tmp_path / 'source'
    frames = [Image.new('RGB', (30,30), color) for color in ['red','blue']]
    frames[0].save(source, format=fmt, save_all=True, append_images=frames[1:], duration=[100,250], loop=0)
    result = prepare(source, tmp_path)
    assert result['source_frame_count'] == 2
    assert result['coverage'] == 'all_frames'
    assert result['frames'][1]['time_label'] == '0.100s'
    with Image.open(result['path']) as image:
        assert image.size == (1080,882)
        assert image.getpixel((540,130))[2] > 200


def test_time_sampling_not_index_sampling(tmp_path):
    source = tmp_path / 'source.gif'
    frames = [Image.new('RGB',(20,20),(i*20,0,0)) for i in range(12)]
    frames[0].save(source, save_all=True, append_images=frames[1:], duration=[10000]+[100]*11)
    result = prepare(source,tmp_path)
    assert [f['source_index'] for f in result['frames']] == [0,11]
    assert result['coverage'] == 'sampled'


@pytest.mark.parametrize('limits', [dict(max_bytes=1), dict(max_pixels=1),dict(max_total_pixels=1),dict(max_output_bytes=1)])
def test_budget_failure_no_publication(tmp_path, limits):
    source=tmp_path/'source.png'
    Image.new('RGB',(20,20)).save(source)
    with pytest.raises(ValueError):
        prepare(source,tmp_path,replace(BUDGET,**limits))
    assert not list((tmp_path/'out').glob('*.jpg'))


def test_cancel_propagates(tmp_path):
    source=tmp_path/'source.png'
    Image.new('RGB',(20,20)).save(source)
    def cancel():
        raise InterruptedError('cancelled')
    with pytest.raises(InterruptedError):
        prepare(source,tmp_path,check=cancel)


@pytest.mark.parametrize('error', [SyntaxError('execution check'), InterruptedError('cancelled'), OSError(5, 'I/O failure')])
def test_execution_check_errors_are_not_normalized(tmp_path, error):
    source = tmp_path / 'source.png'
    Image.new('RGB', (10, 10)).save(source)
    checks = 0
    def check():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise error
    with pytest.raises(type(error)) as caught:
        prepare(source, tmp_path, check=check)
    assert caught.value is error
    assert not list((tmp_path / 'out').glob('*.jpg'))


def test_strict_sheet_rejects_missing_and_overflow(tmp_path):
    extractor=DemoFrameExtractor.__new__(DemoFrameExtractor)
    with pytest.raises(ValueError):
        extractor.create_contact_sheet([{}]*10,tmp_path/'bad.jpg',strict=True)
    with pytest.raises(FileNotFoundError):
        extractor.create_contact_sheet([{'path':'/not-present'}],tmp_path/'bad.jpg',strict=True)
    assert not (tmp_path/'bad.jpg').exists()
    extractor.create_contact_sheet([{'path':'/not-present'}],tmp_path/'legacy.jpg')
    assert (tmp_path/'legacy.jpg').exists()


def test_hash_change_rejected(tmp_path):
    source=tmp_path/'source.png'
    Image.new('RGB',(20,20)).save(source)
    with pytest.raises(ValueError, match='source_hash_mismatch'):
        prepare_comment_media(source,tmp_path/'out',budget=BUDGET,check_active=lambda:None,expected_hash='wrong')


def test_video_default_bytes_match_baseline(tmp_path):
    import subprocess
    import ast
    source=subprocess.check_output(['git','show','077c0fe:backend/audit_agent/video_processor.py'],text=True)
    tree=ast.parse(source)
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='DemoFrameExtractor')
    method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='create_contact_sheet')
    namespace={'Path':type(tmp_path)}
    exec(compile(ast.Module(body=[method],type_ignores=[]),'<baseline>','exec'),namespace)
    image=tmp_path/'frame.png'
    Image.new('RGB',(20,30),'red').save(image)
    frames=[{'path':str(image),'frame_id':'f1','timestamp':0.25}]
    extractor=DemoFrameExtractor.__new__(DemoFrameExtractor)
    namespace['create_contact_sheet'](extractor,frames,tmp_path/'baseline.jpg',columns=4,rows=4)
    extractor.create_contact_sheet(frames,tmp_path/'current.jpg',columns=4,rows=4)
    assert (tmp_path/'baseline.jpg').read_bytes()==(tmp_path/'current.jpg').read_bytes()


@pytest.mark.parametrize('field', ['max_bytes','max_pixels','max_total_pixels','max_frames','max_output_bytes'])
@pytest.mark.parametrize('value', [True, 1.5, 0, -1])
def test_integer_budget_required(field, value):
    with pytest.raises(ValueError):
        replace(BUDGET, **{field:value})


@pytest.mark.parametrize('fmt', ['GIF','WEBP'])
@pytest.mark.parametrize('remove', [1,2,12,25])
def test_truncated_animation_never_published(tmp_path, fmt, remove):
    source=tmp_path/'source'
    frames=[Image.new('RGBA',(40,40),c) for c in ['red','blue']]
    frames[0].save(source,format=fmt,save_all=True,append_images=frames[1:],duration=100)
    source.write_bytes(source.read_bytes()[:-remove])
    with pytest.raises(ValueError):
        prepare(source,tmp_path)
    assert not list((tmp_path/'out').glob('*.jpg'))


@pytest.mark.parametrize('disposal',[1,2,3])
def test_transparent_disposal_animation(tmp_path, disposal):
    source=tmp_path/'source.gif'
    a=Image.new('RGBA',(40,40),(255,0,0,0))
    b=a.copy()
    for x in range(10,30):
        for y in range(10,30):
            b.putpixel((x,y),(0,0,255,255))
    a.save(source,save_all=True,append_images=[b,a],duration=[100,250,100],disposal=disposal,loop=0)
    result=prepare(source,tmp_path)
    assert result['coverage']=='all_frames'
    with Image.open(result['path']) as image:
        assert image.getpixel((540,130))[2]>200
        assert all(abs(a-b)<5 for a,b in zip(image.getpixel((180,130)),(248,250,252)))


def test_later_gif_frame_dimensions_are_attachment_failure(tmp_path):
    source = tmp_path / 'later-frame.gif'
    a, b = [Image.new('RGB', (10, 10), color) for color in ('red', 'blue')]
    a.save(source, save_all=True, append_images=[b], duration=100, optimize=False)
    data = bytearray(source.read_bytes())
    descriptor = b'\x2c\x00\x00\x00\x00\x0a\x00\x0a\x00'
    first = data.index(descriptor)
    second = data.index(descriptor, first + len(descriptor))
    data[second+5:second+9] = (30000).to_bytes(2, 'little') * 2
    source.write_bytes(data)
    with pytest.raises(ValueError, match='frame_pixel_budget'):
        prepare(source, tmp_path)
    assert not list((tmp_path/'out').glob('*.jpg'))
