"""A fake WLED device, and a check that Home Assistant reports no deprecated API use."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
import copy
import itertools
import logging
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from custom_components.wled_bedroom_cove_light.dimmer import lasting
from custom_components.wled_bedroom_cove_light.wled import (
    Strip,
    WledClient,
    dimmed,
    gamma_tables,
)

INFO = {
    "name": "Test",
    "mac": "aabbccddeeff",
    "live": False,
    "leds": {"count": 8, "lc": 3, "rgbw": True},
}
OFF = [0, 0, 0, 0]
DEFAULTS = {"sx": 128, "ix": 128, "pal": 0, "grp": 1, "spc": 0, "of": 0}
STATE: dict[str, Any] = {
    "on": False,
    "bri": 77,
    "ps": -1,
    "lor": 0,
    "nl": {"on": False},
    "seg": [
        {
            "id": 0,
            "start": 0,
            "stop": 4,
            "on": True,
            "bri": 255,
            "fx": 9,
            "col": [[9, 8, 7, 6], OFF, OFF],
            **DEFAULTS,
        },
        {
            "id": 1,
            "start": 4,
            "stop": 8,
            "on": True,
            "bri": 200,
            "fx": 9,
            "col": [[1, 2, 3, 4], OFF, OFF],
            **DEFAULTS,
        },
    ],
}
GAMMA = gamma_tables({})
LEVELS = lasting(set(GAMMA[0]), 2, halved=True)

DRAW_S = 0.024  # WLED redraws the segments this often
SECOND_S = 1.0  # what it takes for a second when it waits for the next frame


def plain(*color: int, on: bool = True, bri: int = 255) -> dict[str, Any]:
    """A state with one color on both segments."""
    state = copy.deepcopy(STATE)
    state.update(on=on, bri=bri)
    for seg in state["seg"]:
        seg.update(fx=0, bri=255, col=[list(color), OFF, OFF])
    return state


def update(state: dict[str, Any], segs: list[dict[str, Any]]) -> None:
    """Change the settings of segments."""
    for seg in segs:
        target = next(s for s in state["seg"] if s["id"] == seg["id"])
        target.update({k: v for k, v in seg.items() if k != "i"})


def holding(level: float) -> dict[str, Any]:
    """The state in which warm white at a level was left."""
    state = plain(0, 0, 0, 0)
    update(state, Strip(state, GAMMA).white(level)["seg"])
    return state


def drawn(seg: dict[str, Any]) -> bytes:
    """The colors WLED draws on a segment: mode_static_pattern() for effect 83, or else one color."""
    length, step = seg["stop"] - seg["start"], seg["grp"] + seg["spc"]
    pixels = [bytes(4)] * length
    for k in range(-(-length // step)):
        second = seg["fx"] == 83 and k % (seg["sx"] + seg["ix"] + 2) > seg["sx"]
        for i in range(k * step, min(k * step + seg["grp"], length)):
            pixels[(i + seg["of"]) % length] = bytes(seg["col"][second])
    return b"".join(pixels)


class _Receiver(asyncio.DatagramProtocol):
    def __init__(self, receive: Callable[[bytes], None]) -> None:
        self.receive = receive

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        self.receive(data)


class FakeWled:
    """Enough of WLED to know every picture its LEDs show."""

    def __init__(self) -> None:
        """Start with a light that's off, two segments of four RGBW pixels."""
        self.state = copy.deepcopy(STATE)
        self.info = dict(INFO)
        self.cfg: dict[str, Any] | None = {}  # None: hidden behind a settings PIN
        self.posts: list[dict[str, Any]] = []
        self.packets: list[bytes] = []
        self.lit: list[bytes] = []  # what the LEDs showed, RGBW
        self.tasks: list[asyncio.Task[None]] = []  # that end before it does
        self.live = False
        self.brightness = 0
        self.pixels = self.drawn = bytes(32)
        self.timers: list[asyncio.TimerHandle] = []
        self.timeout: asyncio.TimerHandle | None = None
        app = web.Application()
        app.router.add_get("/json/info", self._info)
        app.router.add_get("/json/state", self._state)
        app.router.add_get("/cfg.json", self._cfg)
        app.router.add_post("/json/state", self._post)
        self.server = TestServer(app, host="127.0.0.1")
        self.session: aiohttp.ClientSession
        self.udp: asyncio.DatagramTransport

    def become(self, state: dict[str, Any]) -> None:
        """Show a state, as if it had been there for long."""
        self.state = copy.deepcopy(state)
        self.brightness = state["bri"] if state["on"] else 0
        self.draw()
        self.lit = self.lit[-1:]

    @property
    def strip(self) -> Strip:
        """What the integration makes of the state."""
        return Strip(copy.deepcopy(self.state), GAMMA)

    @property
    def frames(self) -> list[bytes]:
        """The pictures it was sent, one in each packet."""
        return [p[2:] for p in self.packets if p[1]]

    @property
    def streaming(self) -> bool:
        """Whether it shows what it's sent, and not its own colors."""
        return self.live and not self.state["lor"]

    def lapse(self) -> None:
        """Leave live mode, as if the last frame had been long ago: exitRealtime()."""
        if self.timeout is not None:
            self.timeout.cancel()
        if self.live:
            self.live = False
            self.state["lor"] = 0
            self.brightness = self.state["bri"] if self.state["on"] else 0
            self._show()  # without drawing the segments first
            self._later(DRAW_S, self.draw)

    def _later(self, delay: float, action: Callable[[], None]) -> asyncio.TimerHandle:
        timer = asyncio.get_running_loop().call_later(delay, action)
        self.timers.append(timer)
        return timer

    def _receive(self, data: bytes) -> None:
        """handleNotifications(), of protocol 3 only."""
        self.packets.append(data)
        protocol, seconds = data[:2]
        if not seconds:
            self.lapse()
            return
        if not self.live and not self.state["lor"]:  # realtimeLock()
            self.brightness = self.brightness or self.state["bri"]
        self.live = True
        if self.timeout is not None:
            self.timeout.cancel()
        self.timeout = self._later(seconds * SECOND_S, self.lapse)
        if self.streaming and protocol == 3:
            self.pixels = data[2:]
            self._show()

    def _show(self) -> None:
        """WS2812FX::show(): the stream while live, else the segments as last drawn."""
        own = bytes(GAMMA[0][v] for v in self.drawn)
        pixels = self.pixels if self.streaming else own
        colors = itertools.batched(pixels, 4, strict=True)
        self.lit.append(b"".join(dimmed(bytes(c), self.brightness) for c in colors))

    def draw(self) -> None:
        """WS2812FX::service(), which WLED skips during a stream."""
        if self.streaming:
            return
        for seg in self.state["seg"]:
            if not seg.get("frz"):
                self._fill(seg, drawn(seg))
        self._show()

    def _fill(self, seg: dict[str, Any], pixels: bytes) -> None:
        start, stop = 4 * seg["start"], 4 * seg["stop"]
        self.drawn = self.drawn[:start] + pixels + self.drawn[stop:]

    async def _info(self, _: web.Request) -> web.Response:
        return web.json_response({**self.info, "live": self.live})

    async def _state(self, _: web.Request) -> web.Response:
        return web.json_response(self.state)

    async def _cfg(self, _: web.Request) -> web.Response:
        if self.cfg is None:
            raise web.HTTPUnauthorized
        return web.json_response(self.cfg)

    async def _post(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.posts.append(body)
        for k in ("on", "bri", "lor", "nl"):
            if k in body:
                self.state[k] = body[k]
        for seg in body.get("seg", []):
            update(self.state, [seg])
            if "i" in seg:  # single pixels, on a cleared and frozen segment
                target = next(s for s in self.state["seg"] if s["id"] == seg["id"])
                assert not target.get("frz")
                target["frz"] = True
                pixels = [bytes(4)] * (target["stop"] - target["start"])
                for start, stop, color in itertools.batched(seg["i"], 3, strict=True):
                    pixels[start:stop] = [bytes(color)] * (stop - start)
                self._fill(target, b"".join(pixels))
        if body.keys() & {"on", "bri", "seg"}:
            self.brightness = self.state["bri"] if self.state["on"] else 0
        self._later(DRAW_S, self.draw)
        return web.json_response({"success": True})

    async def start(self) -> None:
        """Listen on ephemeral ports."""
        await self.server.start_server()
        self.udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Receiver(self._receive), local_addr=("127.0.0.1", 0)
        )
        self.session = aiohttp.ClientSession()

    def client(self, timeout: float = 5.0) -> WledClient:
        """A client for this device."""
        return WledClient(
            self.session,
            "127.0.0.1",
            http_port=self.server.port or 0,
            udp_port=self.udp.get_extra_info("sockname")[1],
            timeout=timeout,
        )

    async def close(self) -> None:
        """Stop listening."""
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for timer in self.timers:
            timer.cancel()
        await self.session.close()
        self.udp.close()
        await self.server.close()


@pytest.fixture
async def wled(socket_enabled: None) -> AsyncIterator[FakeWled]:
    """A fake WLED device on localhost."""
    fake = FakeWled()
    await fake.start()
    yield fake
    await fake.close()


@pytest.fixture(autouse=True)
def no_deprecated_api_use(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail when Home Assistant reports this integration for a deprecated API."""
    yield
    reports = [
        message
        for record in caplog.get_records("setup") + caplog.get_records("call")
        if record.levelno >= logging.WARNING
        and "wled_bedroom_cove_light" in (message := record.getMessage())
        and ("Detected" in message or "deprecated" in message)
    ]
    assert not reports
