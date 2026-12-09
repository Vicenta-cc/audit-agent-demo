"""Exercise the real App media entry points with no sockets or browser process."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from backend.audit_agent import crawler_route as routes
from backend.investigation_creation.errors import LeaseLostError


class Health:
    def __init__(self):
        self.lost = False
        self.calls = 0

    def checkpoint(self):
        self.calls += 1
        if self.lost:
            raise LeaseLostError('offline owner replaced')


@pytest.mark.parametrize('loss', ['entry', 'reservation', 'body'])
def test_media_hop_rechecks_owner_and_always_releases_reserved_capacity(monkeypatch, loss):
    health = Health()
    events = []
    snapshot = SimpleNamespace(account_id='a', proxy_id='p', route_mode='proxy_required',
                               binding_revision=1, config_revision=1, httpx_proxy=lambda: None)
    bundle = SimpleNamespace(snapshot=snapshot, account_id='a', owner_id='u', child_active=True,
                             execution_health=health)

    class Slot:
        async def __aexit__(self, *args):
            events.append('release')

    async def reserve(timeout):
        events.append('reserve')
        if loss == 'reservation':
            health.lost = True
        return Slot()

    async def ensure_open():
        events.append('open')

    helper = SimpleNamespace(call=asyncio.run, reserve=reserve, ensure_open=ensure_open,
                             session=SimpleNamespace(check_stop=lambda: None))

    class Response:
        status_code = 200
        headers = {}

        async def aiter_bytes(self):
            yield b'first'
            if loss == 'body':
                health.lost = True
            yield b'stale'

    class Stream:
        async def __aenter__(self):
            events.append('GET')
            return Response()

        async def __aexit__(self, *args):
            events.append('stream_closed')

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, *args, **kwargs):
            return Stream()

    monkeypatch.setattr(routes, 'authorize_route_owner', lambda *a, **k: None)
    monkeypatch.setattr(routes, 'resolve_account_route', lambda *a, **k: snapshot)
    monkeypatch.setattr(routes, '_asset_helper', lambda *a, **k: helper)
    monkeypatch.setattr(routes, '_require_live_child', lambda *a: None)
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    health.lost = loss == 'entry'
    chunks = []
    with pytest.raises(LeaseLostError):
        routes.download_asset_hop(bundle, 'https://offline.invalid/media', {}, 1, True, chunks.append)
    assert health.calls > 0
    if loss == 'entry':
        assert events == [] and chunks == []
    else:
        assert events.count('release') == 1
        assert ('GET' in events) is (loss == 'body')
        assert chunks == ([b'first'] if loss == 'body' else [])


def test_parent_route_renewal_rechecks_after_waiting_for_child_ticket(monkeypatch):
    from backend.audit_agent.crawler_request_authority import parent_authority_renew_ticket
    health = Health()
    snapshot = SimpleNamespace(operation_id='r', snapshot_digest='d', context_id='c')

    def ticket(*args, **kwargs):
        health.lost = True
        return {'lease_version': 2}

    bundle = SimpleNamespace(snapshot=snapshot, owner_id='u', execution_health=health,
                             route_operation_store=SimpleNamespace(ticket=ticket))
    monkeypatch.setattr(routes, 'require_route_renewal', lambda *a, **k: None)
    with pytest.raises(LeaseLostError):
        parent_authority_renew_ticket(bundle, {'lease_version': 1}, authority_retry=False)


def test_existing_borrowed_media_session_stops_before_next_reservation():
    health = Health()
    health.lost = True
    helper = object.__new__(routes._BorrowedChildSession)
    helper.bundle = SimpleNamespace(execution_health=health,
        snapshot=SimpleNamespace(local_direct_pinned=True),
        child_receipt_pipe=SimpleNamespace(live_pinned_context=lambda: 'context'))
    helper.session = SimpleNamespace(pinned_context_active=True, _gate=object())
    with pytest.raises(LeaseLostError):
        asyncio.run(helper.ensure())


def test_probe_does_not_start_if_claim_is_lost_while_reserving_budget():
    health = Health()
    events = []

    def reserve(kind):
        assert kind == 'boundary'
        events.append('budget_reserved')
        health.lost = True

    async def sample():
        pytest.fail('probe started after execution was lost during budget reservation')

    helper = object.__new__(routes._BorrowedChildSession)
    helper.bundle = SimpleNamespace(execution_health=health,
        snapshot=SimpleNamespace(local_direct_pinned=False),
        child_receipt_pipe=SimpleNamespace(receipt=lambda: object()))
    helper.session = SimpleNamespace(budget=SimpleNamespace(reserve=reserve), _http_sample=sample)
    with pytest.raises(LeaseLostError):
        asyncio.run(helper.ensure())
    assert events == ['budget_reserved']
