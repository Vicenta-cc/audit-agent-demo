"""Exercise real stream deadlines using a virtual clock and no provider calls."""
import asyncio
import base64
import json
from unittest.mock import Mock

import pytest

from backend.audit_agent.xfyun_asr import XfyunAPIError, XfyunASRClient


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    clock = 0.0

    def time(self):
        return self.clock

    def _run_once(self):
        if not self._ready and self._scheduled:
            self.clock = max(self.clock, self._scheduled[0]._when)
        super()._run_once()


def run_virtual(coroutine):
    loop = VirtualTimeLoop()
    try:
        result = loop.run_until_complete(asyncio.wait_for(coroutine, timeout=500))
        assert not asyncio.all_tasks(loop), "stream left background tasks running"
        return result, loop.time()
    finally:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()


def message(status, code=0, text=None):
    result = {"header": {"status": status, "code": code, "sid": "test-session"}}
    if text is not None:
        payload = {"sn": 0, "ws": [{"cw": [{"w": text}]}]}
        result["payload"] = {"result": {"text": base64.b64encode(json.dumps(payload).encode()).decode()}}
    return json.dumps(result)


class Socket:
    def __init__(self, *, send_delay=0, final_delay=0, receive=None):
        self.sent = []
        self.send_started = asyncio.Event()
        self.end_sent = asyncio.Event()
        self.received = 0
        self.send_delay = send_delay
        self.final_delay = final_delay
        self.receive = receive
        self.closed = False

    async def send(self, raw):
        payload = json.loads(raw)
        self.sent.append(payload)
        self.send_started.set()
        await asyncio.sleep(self.send_delay)
        if payload["header"]["status"] == 2:
            self.end_sent.set()

    async def recv(self):
        self.received += 1
        if self.received == 1:
            return message(0)
        if self.receive:
            return await self.receive(self)
        await self.end_sent.wait()
        await asyncio.sleep(self.final_delay)
        return message(2, text="recognized")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True


@pytest.fixture
def connect(monkeypatch):
    factory = Mock()
    monkeypatch.setattr("websockets.connect", factory)
    return factory


def stream(socket, connect, seconds=60):
    connect.return_value = socket
    client = XfyunASRClient.__new__(XfyunASRClient)
    client.proxy_url = None
    client.app_id = "test-app"
    client._signed_url = lambda: "wss://example.invalid"
    return client._stream_pcm(bytes(32000 * seconds))


def test_no_intermediate_results_allows_full_audio_and_fresh_final_wait(connect):
    socket = Socket(final_delay=40)
    (payloads, sid), elapsed = run_virtual(stream(socket, connect))
    assert len(socket.sent) == 1500
    assert socket.sent[0]["header"]["status"] == 0
    assert socket.sent[-1]["header"]["status"] == 2
    assert elapsed == pytest.approx(59.96 + 40)
    assert XfyunASRClient._merge_payloads(payloads)[0] == "recognized"
    assert sid == "test-session"
    assert socket.closed
    assert connect.call_args.kwargs["open_timeout"] == 20


async def intermediate_only(socket):
    await asyncio.sleep(1)
    return message(1)


@pytest.mark.parametrize("receive", [None, intermediate_only])
def test_blocked_send_times_out_at_90_even_with_intermediate_responses(connect, receive):
    socket = Socket(send_delay=1000, receive=receive)
    async def check():
        with pytest.raises(TimeoutError, match="audio send timed out"):
            await stream(socket, connect)
    _, elapsed = run_virtual(check())
    assert elapsed == 90
    assert len(socket.sent) == 1
    assert socket.closed


@pytest.mark.parametrize("receive", [None, intermediate_only])
def test_final_result_timeout_is_45_after_end_frame(connect, receive):
    socket = Socket(final_delay=1000, receive=receive)
    async def check():
        with pytest.raises(TimeoutError, match="final result timed out"):
            await stream(socket, connect)
    _, elapsed = run_virtual(check())
    assert elapsed == pytest.approx(59.96 + 45)
    assert socket.end_sent.is_set()
    assert socket.closed


@pytest.mark.parametrize("code", [0, 10101])
def test_early_terminal_response_stops_blocked_sender(connect, code):
    async def terminal(socket):
        await socket.send_started.wait()
        return message(2, code=code)
    socket = Socket(send_delay=1000, receive=terminal)
    async def check():
        if code:
            with pytest.raises(XfyunAPIError, match="10101"):
                await stream(socket, connect)
        else:
            assert await stream(socket, connect) == ([], "test-session")
    _, elapsed = run_virtual(check())
    assert elapsed == 0
    assert len(socket.sent) == 1
    assert socket.closed


@pytest.mark.parametrize("during_send", [True, False])
def test_cancellation_cleans_up_sender_and_receiver(connect, during_send):
    socket = Socket(send_delay=1000 if during_send else 0, final_delay=1000)
    async def check():
        task = asyncio.create_task(stream(socket, connect, seconds=1))
        await (socket.send_started if during_send else socket.end_sent).wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run_virtual(check())
    assert socket.closed


def test_transport_send_error_is_preserved(connect):
    socket = Socket()
    async def failed_send(raw):
        raise OSError("test transport error")
    socket.send = failed_send
    async def check():
        with pytest.raises(OSError, match="test transport error"):
            await stream(socket, connect)
    run_virtual(check())
    assert socket.closed
