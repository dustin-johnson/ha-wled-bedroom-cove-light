"""A stock WLED device: its JSON API, its DDP realtime input, and the settings that affect streamed color."""

import asyncio
from enum import StrEnum
import itertools
from typing import Any

import aiohttp
from yarl import URL

from .dimmer import closest, lasting, warm, warm_level
from .picture import Rgbw, Segment, level_of

DDP_PORT = 4048
DDP_MAX_DATA = 1440  # 360 RGBW pixels per packet
BLACK = [0, 0, 0, 0]
PATTERN = 83  # effect Solid Pattern: sx + 1 pixels in the first color, ix + 1 in the second, ...
PATTERN_MAX = 256

type Json = dict[str, Any]


class WledError(Exception):
    """The WLED device could not be reached."""


class WledNotLive(WledError):
    """HTTP works, but the realtime stream never reaches the device."""


class Problem(StrEnum):
    """A device setting that stops or distorts what is streamed."""

    NO_WHITE = "no_white"
    REALTIME_OFF = "realtime_off"
    GAMMA_APPLIED = "gamma_applied"
    MAIN_SEGMENT_ONLY = "main_segment_only"
    AUTO_WHITE = "auto_white"


BLOCKING = frozenset({Problem.NO_WHITE, Problem.REALTIME_OFF})


class WledClient:
    """WLED's JSON API over HTTP, and its DDP realtime input over UDP."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        *,
        http_port: int = 80,
        ddp_port: int = DDP_PORT,
        timeout: float = 5.0,
    ) -> None:
        """Talk to the device at `host` through `session`."""
        self.host = host
        self.ddp_port = ddp_port
        self._session = session
        self._base = URL.build(scheme="http", host=host, port=http_port)
        self._timeout = timeout
        self._transport: asyncio.DatagramTransport | None = None
        self._seq = 0

    async def _request(
        self, path: str, body: Json | None = None, timeout: float | None = None
    ) -> Json:
        try:
            async with self._session.request(
                "GET" if body is None else "POST",
                self._base.with_path(path),
                json=body,
                timeout=aiohttp.ClientTimeout(total=timeout or self._timeout),
            ) as resp:
                resp.raise_for_status()
                result: Json = await resp.json()
        except (aiohttp.ClientError, OSError, ValueError) as err:
            raise WledError(f"{self.host}{path}: {err!r}") from err
        return result

    async def info(self, timeout: float | None = None) -> Json:
        """Return /json/info."""
        return await self._request("/json/info", timeout=timeout)

    async def state(self, timeout: float | None = None) -> Json:
        """Return /json/state."""
        return await self._request("/json/state", timeout=timeout)

    async def cfg(self) -> Json:
        """Return /cfg.json."""
        return await self._request("/cfg.json")

    async def post(self, body: Json, timeout: float | None = None) -> None:
        """Apply a partial state."""
        await self._request("/json/state", body, timeout)

    async def open_stream(self) -> None:
        """Open the UDP endpoint that send_frame uses."""
        if self._transport is None:
            loop = asyncio.get_running_loop()
            try:
                self._transport, _ = await loop.create_datagram_endpoint(
                    asyncio.DatagramProtocol, remote_addr=(self.host, self.ddp_port)
                )
            except OSError as err:
                raise WledError(f"{self.host}: {err!r}") from err

    def send_frame(self, data: bytes) -> None:
        """Send RGBW bytes for pixels 0..n-1 as one DDP frame, split into packets."""
        if self._transport is None:
            raise WledError(f"{self.host}: the stream isn't open")
        self._seq = self._seq % 15 + 1
        for off in range(0, len(data), DDP_MAX_DATA):
            chunk = data[off : off + DDP_MAX_DATA]
            flags = (
                0x41 if off + DDP_MAX_DATA >= len(data) else 0x40
            )  # v1, push on the last packet
            header = (
                bytes((flags, self._seq, 0x1B, 0x01))
                + off.to_bytes(4)
                + len(chunk).to_bytes(2)
            )
            self._transport.sendto(header + chunk)

    def close(self) -> None:
        """Close the UDP endpoint."""
        if self._transport is not None:
            self._transport.close()
            self._transport = None


def gamma_table(cfg: Json) -> list[int] | None:
    """WLED's color gamma table, or None if color gamma is off (cfg.cpp, colors.cpp)."""
    gc = cfg.get("light", {}).get("gc", {})
    val = float(gc.get("val", 2.2))
    col = float(gc.get("col", val))
    if col == 1.0 or val < 0.1 or val > 3.0:
        return None
    return [int((i / 255) ** val * 255 + 0.5) for i in range(256)]


def color_input_for(level: int, table: list[int] | None) -> int:
    """Color value that WLED's gamma turns into `level`, or the closest it can reach."""
    if table is None or not level:
        return level
    return min(range(256), key=lambda x: (abs(table[x] - level), -x))


def _dark_middle(seg: Json) -> tuple[int, int] | None:
    """Where a segment that's lit at both ends, as `Strip` leaves it, is dark; None for any other effect."""
    ends, dark = seg.get("sx", 0) + 1, seg.get("ix", 0) + 1
    if (
        seg.get("fx") != PATTERN
        or seg["stop"] - seg["start"] != 2 * ends + dark
        or [seg.get(k) for k in ("pal", "grp", "spc", "of")] != [0, 1, 0, 0]
        or any(seg["col"][1])
    ):
        return None
    return seg["start"] + ends, seg["start"] + ends + dark


class Strip:
    """What WLED shows by itself, and the states that make it show plain colors or a half lit strip."""

    def __init__(self, state: Json, gamma: list[int] | None) -> None:
        """Read /json/state; `gamma` is the device's color gamma table."""
        segs = [s for s in state.get("seg", []) if s.get("stop", 0) > s.get("start", 0)]
        if not segs:
            raise WledError("the light has no segments")
        self._gamma = gamma
        self.segments = {
            s["id"]: Segment(s["start"], s["stop"] - s["start"]) for s in segs
        }
        last = segs[-1]["stop"] - segs[-1]["start"]
        self.levels = lasting(  # of warm white that WLED can show
            set(gamma or range(256)), len(segs), halved=3 <= last <= 2 * PATTERN_MAX
        )
        self.saved: Json = {k: state[k] for k in ("on", "bri", "seg")}
        self.bri: int = state["bri"] if state["on"] else 0
        lit = [s for s in segs if self.bri and s.get("on", True)]
        # an effect, or single pixels someone set; only WLED knows what they look like
        self.effect = any(
            s.get("frz") or (s.get("fx") and not _dark_middle(s)) for s in lit
        )
        picture = bytearray(4 * max(s["stop"] for s in segs))
        if not self.effect:
            for s in lit:
                start, stop = 4 * s["start"], 4 * s["stop"]
                color = self._shown(s["col"][0], s.get("bri", 255))
                picture[start:stop] = color * (s["stop"] - s["start"])
                if middle := _dark_middle(s):
                    start, stop = middle
                    picture[4 * start : 4 * stop] = bytes(4 * (stop - start))
        self.picture = bytes(picture)  # RGBW as the LEDs get it

    def now(self, state: Json) -> Strip:
        """The same strip, from a newer /json/state."""
        return Strip(state, self._gamma)

    def _shown(self, color: list[int], bri: int) -> bytes:
        levels = [round(v * bri / 255) for v in (*color, 0)[:4]]
        if self._gamma is not None:
            levels = [self._gamma[v] for v in levels]
        return bytes(round(v * self.bri / 255) for v in levels)

    def level(self, weights: Rgbw) -> float:
        """The level of warm white that's as bright, or the brightness of an effect."""
        if self.effect:
            return self.bri
        segments = list(self.segments.values())
        white = warm_level(segments, self.picture)
        return level_of(self.picture, segments, weights) if white is None else white

    def reachable(self, level: float) -> float:
        """The level of warm white closest to `level` that WLED can show."""
        return closest(level, self.levels)

    def colors(self, picture: bytes) -> Json:
        """The state that shows a picture with a single color per segment, at full brightness.

        A segment may also have its color at both ends only.
        """
        segments = [
            self._segment(i, picture[4 * s.start : 4 * (s.start + s.length)])
            for i, s in self.segments.items()
        ]
        return {
            "on": True,
            "bri": 255,
            "tt": 0,
            "lor": 0,
            "nl": {"on": False},
            "seg": [*segments, *({"id": i, "frz": False} for i in self.segments)],
        }

    def shows(self, picture: bytes) -> bool:
        """Whether it has the colors of a picture."""
        return self.colors(self.picture) == self.colors(picture)

    def bri_within(self, maximum: float) -> int:
        """Its brightness, or less if any channel gets more than the maximum."""
        most = self.bri if self.effect else max(self.picture)
        return round(self.bri * min(1.0, maximum / most))

    def white(self, level: float) -> Json:
        """The state that shows warm white at a level."""
        return self.colors(warm(self.segments.values(), level, len(self.picture)))

    def off(self, level: float) -> Json:
        """The state that's off, ends the stream, and turns on as warm white at a level."""
        return {**self.white(level), "on": False, "live": False}

    def _segment(self, i: int, picture: bytes) -> Json:
        pixels = list(itertools.batched(picture, 4, strict=True))
        length, dark = len(pixels), pixels.count((0, 0, 0, 0))
        color = [color_input_for(c, self._gamma) for c in pixels[0]]
        state = {
            "id": i,
            "on": True,
            "bri": 255,
            "fx": 0,
            "col": [color, BLACK, BLACK],
            "i": [0, length, color],  # since WLED draws no effects during a stream
        }
        if any(color) and dark:
            ends = (length - dark) // 2
            state |= {"fx": PATTERN, "sx": ends - 1, "ix": dark - 1, "pal": 0}
            state |= {"grp": 1, "spc": 0, "of": 0}
            state["i"] = [0, ends, color, ends + dark, length, color]
        return state


def check_device(info: Json, cfg: Json) -> set[Problem]:
    """Settings that stop (BLOCKING) or distort what is streamed."""
    problems = set()
    leds = info.get("leds", {})
    if not (leds.get("lc", 0) & 0x02 or leds.get("rgbw")):
        problems.add(Problem.NO_WHITE)
    live = cfg.get("if", {}).get("live", {})
    if not live.get("en", True):
        problems.add(Problem.REALTIME_OFF)
    if not live.get("no-gc", True) and gamma_table(cfg) is not None:
        problems.add(Problem.GAMMA_APPLIED)
    if live.get("mso"):
        problems.add(Problem.MAIN_SEGMENT_ONLY)
    led = cfg.get("hw", {}).get("led", {})
    modes = [led.get("rgbwm", 255)] + [b.get("rgbwm", 0) for b in led.get("ins", [])]
    if any(m in {1, 2, 4} for m in modes):
        problems.add(Problem.AUTO_WHITE)
    return problems


async def probe(client: WledClient) -> tuple[Json, Json, set[Problem]]:
    """Info, cfg (empty if a settings PIN hides it, so WLED defaults are assumed) and check_device's problems."""
    info = await client.info()
    try:
        cfg = await client.cfg()
    except WledError:
        cfg = {}
    return info, cfg, check_device(info, cfg)
