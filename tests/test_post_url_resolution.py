from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.audit_agent import creator_url as urls

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/single_post/targets.json').read_text())
A = FIXTURE['target_a']
B = FIXTURE['target_b']
ID = A.rsplit('/', 1)[1]
SHORT = FIXTURE['short_url']


@pytest.fixture
def redirect(monkeypatch):
    mock = Mock(return_value=FIXTURE['redirect'])
    monkeypatch.setattr(urls, '_read_share_redirect', mock)
    return mock


@pytest.mark.parametrize('value', [A, A + '/', A + '?from=share',
    f'https://www.iesdouyin.com/share/video/{ID}/',
    f'https://www.douyin.com/?modal_id={ID}',
    FIXTURE['homepage'] + f'?modal_id={ID}',
    A + f'?modal_id={ID}', A.replace('https:', 'http:')])
def test_canonical_video_url_is_pure(value, redirect):
    assert urls.validate_post_url('dy', value) == A
    assert urls.resolve_post_url('dy', value) == A
    redirect.assert_not_called()


@pytest.mark.parametrize('value', [SHORT, FIXTURE['share_text'], f'看看这个：（{SHORT}）。', SHORT + '\n' + SHORT])
def test_single_share_resolves_once(value, redirect):
    assert urls.resolve_post_url('dy', value) == A
    redirect.assert_called_once()
    assert redirect.call_args.args == (SHORT,)


def test_full_video_share_prose_is_not_saved(redirect):
    assert urls.resolve_post_url('dy', f'调查这个视频 {A} 谢谢') == A
    redirect.assert_not_called()


@pytest.mark.parametrize('value', [
    '', '7713537910259250825', 'x' * 4001,
    FIXTURE['homepage'], 'https://www.douyin.com/note/' + ID,
    'https://www.iesdouyin.com/share/note/' + ID,
    'https://www.douyin.com/video/0', 'https://www.douyin.com/video/000',
    'https://www.douyin.com/video/0123', 'https://www.douyin.com/video/１２３',
    'https://www.douyin.com/video/%31%32%33',
    'https://www.douyin.com/video/123/extra',
    'https://www.douyin.com/login?modal_id=' + ID,
    A + '?modal_id=123', A + f'?modal_id={ID}&modal_id={ID}',
    'https://www.douyin.com/?modal_id=&modal_id=' + ID,
    A + '#/video/123', SHORT + '#fragment',
    'https://evil.douyin.com/video/' + ID,
    'https://www.douyin.com.evil.example/video/' + ID,
    'https://user:password@www.douyin.com/video/' + ID,
    'https://www.douyin.com:8443/video/' + ID,
    'https://www.douyin.com:bad/video/' + ID,
    'http://127.0.0.1/video/' + ID,
    'https://www.douyin.com\\@127.0.0.1/video/' + ID,
    'file:///etc/passwd', 'https://[', f'{A} {B}', f'{SHORT} {B}',
])
def test_invalid_or_ambiguous_targets_do_not_fetch(value, redirect):
    with pytest.raises(urls.PostUrlValidationError):
        urls.resolve_post_url('dy', value)
    redirect.assert_not_called()


@pytest.mark.parametrize('location', [FIXTURE['homepage'], 'https://example.com/video/' + ID,
    'http://127.0.0.1/', A + '#video/123', A + '?modal_id=123',
    'https://www.douyin.com/note/' + ID])
def test_invalid_redirect_is_not_fetched(location, redirect):
    redirect.return_value = location
    with pytest.raises(urls.PostUrlValidationError):
        urls.resolve_post_url('dy', SHORT)
    redirect.assert_called_once()


@pytest.mark.parametrize('platform', ['xhs', 'ks', 'unknown'])
def test_other_platforms_not_in_single_video_scope(platform, redirect):
    with pytest.raises(urls.PostUrlValidationError):
        urls.resolve_post_url(platform, A)
    with pytest.raises(urls.PostUrlValidationError):
        urls.validate_post_url(platform, A)
    redirect.assert_not_called()


def test_saved_target_does_not_depend_on_short_link_later(redirect):
    saved = urls.resolve_post_url('dy', SHORT)
    redirect.side_effect = TimeoutError('short link expired')
    assert urls.validate_post_url('dy', saved) == A
    redirect.assert_called_once()
    with pytest.raises(urls.PostUrlValidationError):
        urls.validate_post_url('dy', SHORT)


def test_relative_hops_share_one_deadline(redirect):
    redirect.side_effect = ['/second/', FIXTURE['redirect']]
    assert urls.resolve_post_url('dy', SHORT) == A
    assert redirect.call_args_list[1].args == ('https://v.douyin.com/second/',)
    assert redirect.call_args_list[0].kwargs['deadline'] == redirect.call_args_list[1].kwargs['deadline']


def test_cycle_and_hop_budget_remain_bounded(redirect):
    redirect.return_value = SHORT
    with pytest.raises(urls.PostUrlValidationError):
        urls.resolve_post_url('dy', SHORT)
    assert redirect.call_count == 1
    redirect.reset_mock()
    redirect.side_effect = [f'/hop-{n}/' for n in range(10)]
    with pytest.raises(urls.PostUrlValidationError):
        urls.resolve_post_url('dy', SHORT)
    assert redirect.call_count == 5


@pytest.mark.parametrize('failure', [TimeoutError(), OSError(), ValueError(), urls.http.client.HTTPException()])
def test_network_failure_has_video_message(failure, redirect):
    redirect.side_effect = failure
    with pytest.raises(urls.PostUrlValidationError, match='暂时无法解析抖音作品'):
        urls.resolve_post_url('dy', SHORT)


def test_expired_link_has_video_message(redirect):
    redirect.return_value = ''
    with pytest.raises(urls.PostUrlValidationError, match='暂时无法解析抖音作品'):
        urls.resolve_post_url('dy', FIXTURE['expired'])



def test_shared_link_extraction_preserves_order_and_deduplicates():
    assert urls.extract_share_urls(f"看看：（{A}）。 {B} {A}") == [A, B]
    assert urls.extract_share_urls("没有链接") == []
