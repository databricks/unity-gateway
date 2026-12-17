"""The Codex smart-routing interposer, run as a real loopback server in front of a fake app-server."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from ucode.smart_routing import codex_interposer

LOOPBACK = "127.0.0.1"
TOKEN = "interposer-session-token"
EVIL_ORIGIN = "http://evil.example"


class _FakeAppServer:
    """Echoes each frame and records the headers and frames it receives."""

    def __init__(self) -> None:
        self.handshakes: list[dict[str, str]] = []
        self.frames: list[str] = []
        self.port: int | None = None
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._done: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        assert self._ready.wait(5)

    def stop(self) -> None:
        self._loop.call_soon_threadsafe(self._done.set)
        self._thread.join(5)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())

    async def _serve(self) -> None:
        async def handler(ws):
            self.handshakes.append({k.lower(): v for k, v in ws.request.headers.raw_items()})
            async for frame in ws:
                self.frames.append(frame)
                await ws.send(frame)

        self._done = asyncio.Event()
        server = await serve(handler, LOOPBACK, 0, max_size=None)
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        await self._done.wait()
        server.close()
        await server.wait_closed()


@pytest.fixture
def upstream():
    server = _FakeAppServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def start_interposer(upstream, tmp_path):
    stops = []

    def start(ws_token: str | None = TOKEN) -> tuple[int, object]:
        port, stop = codex_interposer.start_interposer_thread(
            LOOPBACK,
            f"ws://{LOOPBACK}:{upstream.port}",
            "model-x",
            ws_token=ws_token,
            log_path=tmp_path / "interposer.log",
        )
        stops.append(stop)
        return port

    yield start
    for stop in stops:
        stop()


def _handshake(port: int, *, token: str | None = None, origin: str | None = None) -> str:
    """Connect as a TUI would, send one request, and return the echoed reply."""
    headers = {"Authorization": f"Bearer {token}"} if token is not None else None

    async def attempt() -> str:
        async with connect(
            f"ws://{LOOPBACK}:{port}/",
            additional_headers=headers,
            origin=origin,
            open_timeout=5,
        ) as ws:
            await ws.send(json.dumps({"id": 1, "method": "thread/list", "params": {}}))
            return await asyncio.wait_for(ws.recv(), 5)

    return asyncio.run(attempt())


def _rejected_status(port: int, **kwargs) -> int:
    with pytest.raises(InvalidStatus) as exc:
        _handshake(port, **kwargs)
    return exc.value.response.status_code


def test_rejects_connection_without_token(start_interposer, upstream):
    port = start_interposer()

    assert _rejected_status(port) == 401
    assert upstream.handshakes == []


def test_rejects_wrong_token(start_interposer, upstream):
    port = start_interposer()

    assert _rejected_status(port, token="not-the-token") == 401
    assert upstream.handshakes == []


def test_fails_closed_when_no_token_is_configured(start_interposer, upstream):
    port = start_interposer(ws_token=None)

    assert _rejected_status(port, token=TOKEN) == 401
    assert upstream.handshakes == []


def test_accepts_token_without_origin_and_relays_frames(start_interposer, upstream):
    port = start_interposer()

    reply = _handshake(port, token=TOKEN)

    assert json.loads(reply) == {"id": 1, "method": "thread/list", "params": {}}
    assert len(upstream.handshakes) == 1
    assert upstream.handshakes[0]["authorization"] == f"Bearer {TOKEN}"
    assert "origin" not in upstream.handshakes[0]


def test_rejects_correct_token_carrying_origin(start_interposer, upstream):
    port = start_interposer()

    assert _rejected_status(port, token=TOKEN, origin=EVIL_ORIGIN) == 403
    assert upstream.handshakes == []


def test_rejects_origin_even_without_token(start_interposer, upstream):
    port = start_interposer()

    assert _rejected_status(port, origin=EVIL_ORIGIN) == 403
    assert upstream.handshakes == []


def test_token_stays_out_of_logs_and_relayed_frames(start_interposer, upstream, tmp_path):
    port = start_interposer()
    _rejected_status(port, token="not-the-token")
    _rejected_status(port, token=TOKEN, origin=EVIL_ORIGIN)
    _handshake(port, token=TOKEN)

    assert TOKEN not in (tmp_path / "interposer.log").read_text()
    assert upstream.frames
    assert all(TOKEN not in frame for frame in upstream.frames)
