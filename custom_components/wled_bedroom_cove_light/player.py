"""Owns a WLED strip while something moves on it: plays fades and animations over DDP."""

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
import json
import math
from typing import Any, Protocol

from .fade import Fade, Glide
from .picture import DEFAULT_LUX, Rgbw, Segment, level_of
from .wled import Json, Strip, WledClient, WledError, WledNotLive

FADE_FPS = 50.0
LINGER_S = (
    1.5  # after the last command, so the next one of a series finds the stream open
)
KEEPALIVE_S = 0.5  # WLED leaves live mode after its realtime timeout (2.5 s by default)
SETTLE_S = 0.2  # time for WLED to draw a new state
EFFECT_OFF_S = 0.8  # time for WLED to fade out an effect
POST_TIMEOUT_S = (
    2.0  # shorter than the realtime timeout, so the picture outlives a lost answer
)
MAX_LEAVE_MISSES = 5
POLL_S = (
    2.0  # how often to check whether someone else changed the light during an animation
)
POLL_TIMEOUT_S = 1.0
MAX_POLL_MISSES = 30  # about a minute of an unreachable device ends the animation
LIVE_CHECKS = 3  # polls without WLED entering live mode before giving up (~6 s)
RESTORE_TIMEOUT_S = 3.0  # when cancelled, e.g. while Home Assistant stops


class Outcome(StrEnum):
    """How an animation ended."""

    COMPLETED = "completed"
    STOPPED = "stopped"
    INTERRUPTED = "interrupted"
    ERROR = "error"


class Animation(Protocol):
    """Pictures for progress 0..1; the last one is a single color."""

    def frame(self, p: float, maximum: float) -> bytes:
        """RGBW bytes for pixels 0..n-1 at progress p (0..1), no channel above the maximum."""


@dataclass(frozen=True, kw_only=True)
class RunSpec:
    """Timing of an animation."""

    duration_s: float
    start_progress: float = 0.0
    speed: float = 1.0
    fps: float = 30.0
    hold_s: float | None = None  # None: keep the last picture; else hold, then go back


@dataclass(kw_only=True)
class _Playing:
    animation: Animation
    spec: RunSpec
    began: bool = False


def _now() -> float:
    return asyncio.get_running_loop().time()


def _signature(state: Json) -> tuple[Any, ...]:
    return (
        state.get("on"),
        state.get("bri"),
        state.get("ps"),
        state.get("lor"),
        state.get("nl", {}).get("on"),
        tuple(
            (
                s.get("id"),
                s.get("on"),
                s.get("fx"),
                s.get("bri"),
                json.dumps(s.get("col")),
            )
            for s in state.get("seg", [])
        ),
    )


class _Watch:
    """Asks WLED whether the stream arrives, and whether someone else changed the light."""

    def __init__(self, client: WledClient) -> None:
        self.live = False
        self._client = client
        self._state: tuple[Any, ...] | None = None
        self._misses = self._checks = 0

    async def changed(self) -> bool:
        """Whether the light isn't as it was the first time this was asked."""
        try:
            state = _signature(await self._client.state(timeout=POLL_TIMEOUT_S))
            if not self.live:
                info = await self._client.info(timeout=POLL_TIMEOUT_S)
                self.live = bool(info.get("live"))
                self._checks += 1
            self._misses = 0
        except WledError:
            self._misses += 1
            if self._misses >= MAX_POLL_MISSES:
                raise
            return False
        if not self.live and self._checks >= LIVE_CHECKS:
            raise WledNotLive(
                f"{self._client.host} isn't receiving the realtime stream "
                f"(DDP, UDP port {self._client.ddp_port})"
            )
        self._state = self._state or state
        return state != self._state


class Player:
    """One turn at the strip, from taking it over as it is to leaving WLED with the result."""

    def __init__(
        self,
        client: WledClient,
        strip: Strip,
        *,
        weights: Rgbw = DEFAULT_LUX,
        maximum: float = 255,
        usual: float = 255,
        on_progress: Callable[[float], None] = lambda _: None,
        on_end: Callable[[Outcome], None] = lambda _: None,
    ) -> None:
        """Prepare to draw.

        No channel gets more than `maximum`, except on the way down from more. `usual` is the
        level WLED gets to turn on at by itself.
        """
        self.client = client
        self.live_confirmed = False
        self._strip = strip
        self._segments = list(strip.segments.values())
        self._weights = weights
        self._maximum = Glide(maximum)
        self._usual = usual
        self._on_progress = on_progress
        self._on_end = on_end
        self._frame = strip.picture  # what the strip shows
        self._fade = self._rest()
        self._playing: _Playing | None = None
        self._before: Json | float = 0.0  # what a stopped animation goes back to
        self._after: Json | None = None  # what WLED shows once the strip is dark
        self._plain = strip.plain  # WLED holds the picture as plain colors
        self._live = False
        self._settled = True
        self._yielded = False
        self._asked = self._next = 0.0
        self._sent = -math.inf

    @property
    def level(self) -> float:
        """How bright the strip is, as a level of warm white."""
        return level_of(self._frame, self._segments, self._weights)

    @property
    def goal(self) -> float:
        """The level it leads to."""
        return self._fade.goal

    @property
    def warm(self) -> bool:
        """Whether the strip shows warm white or nothing, as opposed to an animation or another color."""
        return self._playing is None and self._fade.on is not None

    def fade(self, level: float) -> None:
        """Fade to warm white at a level out of 255, or to off. This ends an animation."""
        self._end(Outcome.INTERRUPTED)
        self._after = None
        self._ask(level)

    def limit(self, maximum: float) -> None:
        """Change the maximum; an animation or a color keeps its share of it, warm white needs a new level."""
        self._asked, self._settled = _now(), False
        self._maximum.aim(maximum, self._asked)
        self._fade.limit(maximum, self._asked)

    def play(
        self, animate: Callable[[list[Segment]], Animation], spec: RunSpec
    ) -> None:
        """Play an animation, once the strip is dark."""
        strip, fade = self._strip, self._fade
        if self._after is not None:
            self._before, self._after = self._after, None
        elif strip.effect or fade.on is None:
            self._before = strip.saved
        else:
            self._before = fade.goal
        self._playing = _Playing(animation=animate(self._segments), spec=spec)
        self._ask(0)

    def stop(self) -> None:
        """End the animation and fade back to what showed before."""
        self._end(Outcome.STOPPED, back=True)

    async def run(self) -> None:
        """Draw until nothing moves and nobody asks for more; cancelling leaves the light in order first."""
        misses = 0
        try:
            await self.client.open_stream()
            if self._strip.effect:  # only WLED can fade its effects
                await self.client.post({"on": False, "tt": 7, "bs": 0})
                await asyncio.sleep(EFFECT_OFF_S)
            while not self._settled:
                await self._enter()
                await self._draw()
                try:
                    await self._leave()
                    misses = 0
                except WledError:
                    misses += 1
                    if misses >= MAX_LEAVE_MISSES:
                        raise
                    self._settled, self._asked = False, _now()
        except BaseException as err:
            cancelled = isinstance(err, asyncio.CancelledError)
            self._end(Outcome.STOPPED if cancelled else Outcome.ERROR, back=True)
            self._frame = self._fade.frame(_now() + 60.0)
            self._settled = True
            with contextlib.suppress(WledError, TimeoutError):
                async with asyncio.timeout(RESTORE_TIMEOUT_S):
                    await self._leave()
            raise
        finally:
            self.client.close()

    def _rest(self) -> Fade:
        return Fade(self._segments, self._frame, self._weights, self._maximum.goal)

    def _ask(self, level: float) -> None:
        self._asked = _now()
        self._fade.aim(self._strip.reachable(self._within(level)), self._asked)
        self._settled = False

    def _within(self, level: float) -> float:
        return min(level, self._maximum.goal)

    def _end(self, outcome: Outcome, *, back: bool = False) -> None:
        playing, self._playing = self._playing, None
        if playing is not None:
            if playing.began:
                self._fade = self._rest()
            if back:
                self._go_back()
            self._on_end(outcome)

    def _go_back(self) -> None:
        if isinstance(self._before, dict):
            self._after = self._before
            self._ask(0)
        else:
            self._ask(self._before)

    async def _enter(self) -> None:
        """Start the stream on the picture that's there."""
        if not self._live:
            if not self._plain:
                await self.client.post(self._strip.colors(self._frame))
            self._live, self._sent = True, -math.inf

    async def _draw(self) -> None:
        while not self._settled:
            now = _now()
            if self._playing is not None and self._fade.done(now):
                await self._animate(self._playing)
                continue
            frame = self._fade.frame(now)
            self._settled = (
                self._fade.done(now)
                and frame == self._frame
                and (now - self._asked >= LINGER_S or not any(frame))
            )
            await self._show(frame, FADE_FPS)

    async def _animate(self, playing: _Playing) -> None:
        spec, watch = playing.spec, _Watch(self.client)
        playing.began = True
        t0 = poll = _now()
        top: float | None = None
        percent = -1
        while self._playing is playing:
            now = _now()
            p = min(
                1.0, spec.start_progress + (now - t0) * spec.speed / spec.duration_s
            )
            maximum = self._maximum.level(now)
            await self._show(playing.animation.frame(p, maximum), spec.fps)
            if self._playing is not playing:
                return
            if int(p * 100) != percent:
                percent = int(p * 100)
                self._on_progress(p)
            if now >= poll:
                poll = now + POLL_S
                changed = await watch.changed()
                self.live_confirmed = watch.live
                if changed and self._playing is playing:
                    self._end(Outcome.INTERRUPTED)
                    self._yielded = self._settled = True
            elif p >= 1.0 and maximum == self._maximum.goal:
                top = top or now
                if now - top >= (spec.hold_s or 0.0):
                    self._end(Outcome.COMPLETED, back=spec.hold_s is not None)

    async def _show(self, frame: bytes, fps: float) -> None:
        """Send a frame if it's news or WLED would stop waiting, then wait for the next one's turn."""
        now = _now()
        if frame != self._frame or now - self._sent >= KEEPALIVE_S:
            self.client.send_frame(frame)
            self._frame, self._sent = frame, now
        self._next = max(self._next + 1.0 / fps, _now())
        await asyncio.sleep(self._next - _now())

    async def _leave(self) -> None:
        """End the stream without a wrong picture in between."""
        post, strip = partial(self.client.post, timeout=POST_TIMEOUT_S), self._strip
        if self._yielded:
            await post({"live": False})
            self._live = self._plain = self._yielded = False
        elif not any(self._frame):
            await post(strip.off(self._within(self._usual)))
            self._live = self._plain = False
            if self._after is not None:
                bri = strip.bri_within(self._maximum.goal)
                await post({**self._after, "bri": bri, "tt": 7, "bs": 0})
        else:
            asked = self._asked
            await post(strip.colors(self._frame))
            if self._asked != asked:
                return
            # The end of a stream shows what WLED drew last, so let it draw the colors first
            await post({"lor": 1})
            await asyncio.sleep(SETTLE_S)
            if self._asked != asked:
                await post({"lor": 0})
                return
            self._live, self._plain = False, True
            with contextlib.suppress(WledError):  # the realtime timeout ends it too
                await post({"lor": 0, "live": False})
