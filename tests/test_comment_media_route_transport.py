"""Exercise the real route-hop wrapper; only HTTP and authority fixtures are fake."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from backend.audit_agent import asset_utils, crawler_route as routes
from backend.audit_agent.config import settings


@pytest.fixture
def transport(monkeypatch):
    events = []
    response = SimpleNamespace(status_code=200, headers={})
    async def chunks():
        yield b'first'
        yield b'second'
    response.aiter_bytes = chunks
    snapshot = SimpleNamespace(account_id='a', proxy_id='p', route_mode='proxy_required',
        binding_revision=1, config_revision=1, httpx_proxy=lambda: None)
    bundle = SimpleNamespace(snapshot=snapshot, account_id='a', owner_id='u', child_active=True)
    class Slot:
        async def __aexit__(self, *args):
            events.append('released')
    async def reserve(timeout):
        events.append('reserved')
        return Slot()
    async def ensure_open():
        pass
    helper = SimpleNamespace(call=asyncio.run, reserve=reserve, ensure_open=ensure_open,
                             session=SimpleNamespace(check_stop=lambda: None))
    class Stream:
        async def __aenter__(self):
            events.append('request')
            return response
        async def __aexit__(self, *args):
            events.append('closed')
    class Client:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def stream(self, *args, **kwargs):
            return Stream()
    monkeypatch.setattr(settings, 'crawler_proxy_trial_id', '')
    monkeypatch.delenv('MEDIACRAWLER_PROXY_TRIAL_ID', raising=False)
    monkeypatch.setattr(routes, 'route_contract', lambda: SimpleNamespace(validate_collection_route_provenance=lambda value: value))
    monkeypatch.setattr(routes, 'authorize_source_route', lambda *a, **k: nullcontext(bundle))
    monkeypatch.setattr(routes, 'authorize_route_owner', lambda *a, **k: None)
    monkeypatch.setattr(routes, 'resolve_account_route', lambda *a, **k: snapshot)
    monkeypatch.setattr(routes, '_asset_helper', lambda *a, **k: helper)
    monkeypatch.setattr(routes, '_require_live_child', lambda *a: None)
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    def download(target, **kwargs):
        return asset_utils.download_url_with_error('https://offline.invalid/media', target,
            collection_route_provenance={'fixture': True}, owner_id='u', execution_id='run',
            required_route=True, **kwargs)
    return download, response, events


def test_comment_byte_limit_is_local_failure_through_real_hop(transport, tmp_path):
    download, _, events = transport
    target = tmp_path / 'media'
    result = download(target, max_bytes=2)
    assert result.path is None and result.error == 'media byte budget exceeded'
    assert events == ['reserved', 'request', 'closed', 'released']
    assert not list(tmp_path.iterdir())
    # Same unchanged route still serves the next attachment.
    assert download(target, max_bytes=100).path.read_bytes() == b'firstsecond'


def test_control_callback_survives_transport_error_sanitization(transport, tmp_path):
    download, _, events = transport
    cancelled = InterruptedError('cancelled')
    def check():
        if 'request' in events:
            raise cancelled
    with pytest.raises(InterruptedError) as raised:
        download(tmp_path / 'media', check_active=check)
    assert raised.value is cancelled
    assert events[-2:] == ['closed', 'released']
    assert not list(tmp_path.iterdir())


def test_retry_after_reaches_attachment_retry_policy(transport, tmp_path):
    download, response, events = transport
    response.status_code = 429
    response.headers = {'retry-after': '1.5', 'set-cookie': 'private'}
    result = download(tmp_path / 'media')
    assert result.status_code == 429 and result.retry_after_seconds == 1.5
    assert events[-2:] == ['closed', 'released']


def test_actual_route_denial_still_propagates(transport, monkeypatch, tmp_path):
    download, _, events = transport
    def deny(*args, **kwargs):
        raise routes.CollectionRouteError('PROXY_REVISION_MISMATCH')
    monkeypatch.setattr(routes, 'resolve_account_route', deny)
    with pytest.raises(routes.CollectionRouteError, match='PROXY_REVISION_MISMATCH'):
        download(tmp_path / 'media', max_bytes=2)
    assert not events
    assert not list(tmp_path.iterdir())


def test_comment_deadline_is_local_failure_through_real_hop(transport, tmp_path):
    from time import monotonic
    download, response, events = transport
    async def slow_chunks():
        await asyncio.sleep(0.1)
        yield b'late'
    response.aiter_bytes = slow_chunks
    result = download(tmp_path / 'media', deadline=monotonic() + 0.01)
    assert result.path is None and result.error == 'media deadline exceeded'
    assert events[-2:] == ['closed', 'released']
    assert not list(tmp_path.iterdir())
