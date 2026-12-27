"""Draws on a WLED strip while anything moves on it: streams fades and animations, and leaves WLED with the result."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
import contextlib
from dataclasses import dataclass
from enum import StrEnum
import json
import math
from typing import Any, Protocol

from .fade import Fade, Glide
from .picture import DEFAULT_LUX, Rgbw, Segment, level_of
from .wled import Json, Strip, WledClient, WledError, WledNotLive

FADE_FPS = 50.0
MAX_STEP_S = 0.04  # how far a frame goes on from the last one, however late it is
REST_S = 1.5  # after the last change, so the next one of a series finds the stream open
REPEAT_S = 0.5  # how often to send a picture that stays, in case a packet got lost
SETTLE_S = 0.1  # time for the last packet to arrive and show
EFFECT_OFF_S = 0.8  # time for WLED to fade out an effect
POST_TIMEOUT_S = 2.0  # much shorter than STREAM_S, so the picture outlives lost answers
WATCH_S = 10.0  # how often to check whether someone else changed the light
POLL_S = 2.0  # and after WLED didn't answer
POLL_TIMEOUT_S = 1.0
MAX_MISSES = 30  # a minute or two of an unreachable device end the turn
LIVE_CHECKS = 20  # without WLED entering live mode before giving up, about 3 s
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
                s.get("start"),
                s.get("stop"),
                s.get("on"),
                s.get("fx"),
                s.get("bri"),
                json.dumps(s.get("col")),
            )
            for s in state.get("seg", [])
        ),
    )


async def _happens(event: asyncio.Event, seconds: float) -> bool:
    """Wait for something, but not for long; whether it happened."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            return await event.wait()
    return False


@contextlib.asynccontextmanager
async def _meanwhile[T](work: Coroutine[Any, Any, T]) -> AsyncIterator[asyncio.Task[T]]:
    """Do something else at the same time, for as long as this lasts."""
    task = asyncio.create_task(work)
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class Player:
    """One turn at the strip, from taking it over as it is to leaving WLED with the result.

    WLED shows the same picture by itself before and after, so nobody sees the stream start or end.
    """

    def __init__(
        self,
        client: WledClient,
        strip: Strip,
        *,
        weights: Rgbw = DEFAULT_LUX,
        maximum: float = 255,
        usual: float = 255,
        on_live: Callable[[], None] = lambda: None,
        on_progress: Callable[[float], None] = lambda _: None,
        on_end: Callable[[Outcome], None] = lambda _: None,
    ) -> None:
        """Prepare to draw.

        No channel gets more than `maximum`, except on the way down from more. `usual` is the
        level WLED gets to turn on at by itself.
        """
        self.client = client
        self.usual = usual
        self._strip = strip
        self._segments = list(strip.segments.values())
        self._weights = weights
        self._maximum = Glide(maximum)
        self._on_live = on_live
        self._on_progress = on_progress
        self._on_end = on_end
        self._frame = strip.picture  # what the strip shows
        self._fade = self._still(self._frame)
        self._playing: _Playing | None = None
        self._before: Json | bytes | float = 0.0  # what showed before an animation
        self._after: Json | bytes | None = None  # what shows once the strip is dark
        if strip.effect:
            self._after = strip.saved
        self._news = asyncio.Event()  # a command
        self._look = asyncio.Event()  # a reason to check on WLED
        self._ready = strip.ready  # WLED shows frames as they are
        self._confirmed = False  # that they arrive
        self._yielded = False  # to someone else
        self._time = 0.0  # of the picture; it goes on with each frame
        self._ticked = self._next = 0.0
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
        return self._playing is None and self._fade.warm

    def fade(self, level: float) -> None:
        """Fade to warm white at a level out of 255, or to off. This ends an animation."""
        self._end(Outcome.INTERRUPTED)
        self._after = None
        self._ask(level)

    def limit(self, maximum: float) -> None:
        """Change the maximum; an animation or a color keeps its share of it, warm white needs a new level."""
        self._maximum.aim(maximum, self._time)
        self._fade.limit(maximum, self._time)
        self._news.set()

    def play(
        self, animate: Callable[[list[Segment]], Animation], spec: RunSpec
    ) -> None:
        """Play an animation, once the strip is dark."""
        fade = self._fade
        if self._after is not None:
            self._before, self._after = self._after, None
        elif fade.warm:
            self._before = fade.goal
        else:
            self._before = self._result()
        self._playing = _Playing(animation=animate(self._segments), spec=spec)
        self._ask(0)

    def stop(self) -> None:
        """End the animation and fade back to what showed before."""
        self._end(Outcome.STOPPED, back=True)

    def look(self) -> None:
        """Check now whether someone else changed the light."""
        self._look.set()

    async def run(self) -> None:
        """Draw until nothing moves and nobody asks for more; cancelling leaves the light in order first."""
        try:
            await self.client.open_stream()
            await self._take_over()
            while self._news.is_set():
                if not (self._ready or self._yielded):
                    await self.client.post(self._strip.colors(self._frame))
                    self._ready = True
                await self._draw()
                await self._leave()
        except BaseException as err:
            cancelled = isinstance(err, asyncio.CancelledError)
            self._end(Outcome.STOPPED if cancelled else Outcome.ERROR, back=True)
            if isinstance(self._after, bytes):
                self._bring_back(self._after)
            self._frame = self._result()
            self._news.clear()
            with contextlib.suppress(WledError, TimeoutError):
                async with asyncio.timeout(RESTORE_TIMEOUT_S):
                    await self._tell()
                    await self._end_stream()
            raise
        finally:
            self.client.close()

    def _still(self, picture: bytes) -> Fade:
        return Fade(self._segments, picture, self._weights, self._maximum.goal)

    def _result(self) -> bytes:
        """The picture that the fade leads to."""
        return self._fade.frame(self._time + 60.0)

    def _ask(self, level: float) -> None:
        self._fade.aim(self._strip.reachable(self._within(level)), self._time)
        self._yielded = False
        self._news.set()

    def _within(self, level: float) -> float:
        return min(level, self._maximum.goal)

    def _end(self, outcome: Outcome, *, back: bool = False) -> None:
        playing, self._playing = self._playing, None
        if playing is not None:
            if playing.began:
                self._fade = self._still(self._frame)
            if back:
                self._go_back()
            self._on_end(outcome)

    def _go_back(self) -> None:
        if isinstance(self._before, dict | bytes):
            self._after = self._before
            self._ask(0)
        else:
            self._ask(self._before)

    def _bring_back(self, picture: bytes) -> None:
        """Have a picture come in that showed before an animation."""
        self._after = None
        self._fade = self._still(picture)
        self._fade.rise(self._time)

    async def _take_over(self) -> None:
        """Get WLED out of an effect, or into a stream that looks the same."""
        strip, post = self._strip, self.client.post
        if strip.effect:  # only WLED can fade its effects
            await post({"on": False, "tt": 7, "bs": 0})
            await asyncio.sleep(EFFECT_OFF_S)
        elif any(self._frame) and not strip.ready:
            await post({"lor": 0, "nl": {"on": False}, "tt": 0})
            await self._confirm(strip.raw)  # its brightness may only change unseen

    async def _confirm(self, raw: bytes | None = None) -> None:
        """Repeat the picture until WLED says that the stream arrives."""
        if self._confirmed:
            return
        for _ in range(LIVE_CHECKS):
            self.client.send_frame(raw or self._frame)
            await asyncio.sleep(SETTLE_S)
            info = await self.client.info(timeout=POLL_TIMEOUT_S)
            if info.get("live"):
                self._confirmed = True
                self._on_live()
                return
        raise WledNotLive(
            f"{self.client.host} isn't receiving the realtime stream "
            f"(UDP port {self.client.udp_port})"
        )

    async def _draw(self) -> None:
        """Draw until nothing moves, or someone else changes the light."""
        while True:
            self._news.clear()
            if self._yielded:
                return
            if not self._settled:
                await self._show(self._fade.frame(self._tick()), FADE_FPS)
            elif self._playing is not None:
                await self._animate(self._playing)
            elif isinstance(self._after, bytes):
                self._bring_back(self._after)
            else:
                return

    @property
    def _settled(self) -> bool:
        """Whether the strip shows the end of the fade."""
        time = self._time
        return self._fade.done(time) and self._fade.frame(time) == self._frame

    async def _animate(self, playing: _Playing) -> None:
        spec = playing.spec
        playing.began = True
        t0 = _now()
        top: float | None = None
        percent = -1
        async with _meanwhile(self._watch()) as watching:
            while self._playing is playing:
                now = _now()
                p = min(
                    1.0, spec.start_progress + (now - t0) * spec.speed / spec.duration_s
                )
                maximum = self._maximum.level(self._tick())
                await self._show(playing.animation.frame(p, maximum), spec.fps)
                if self._playing is not playing:
                    return
                if int(p * 100) != percent:
                    percent = int(p * 100)
                    self._on_progress(p)
                if watching.done():
                    await watching
                    self._end(Outcome.INTERRUPTED)
                    self._yielded, self._ready = True, False
                elif p >= 1.0 and maximum == self._maximum.goal:
                    top = top or now
                    if now - top >= (spec.hold_s or 0.0):
                        self._end(Outcome.COMPLETED, back=spec.hold_s is not None)

    async def _watch(self) -> None:
        """Wait until someone else changes the light."""
        seen: tuple[Any, ...] | None = None
        misses = 0
        while True:
            self._look.clear()
            try:
                await self._confirm()
                state = _signature(await self.client.state(timeout=POLL_TIMEOUT_S))
                misses = 0
            except WledError:
                misses += 1
                if misses >= MAX_MISSES:
                    raise
            else:
                seen = seen or state
                if state != seen:
                    return
            await _happens(self._look, POLL_S if misses else WATCH_S)

    def _tick(self) -> float:
        """Let time go on for the next frame."""
        now = _now()
        self._time += min(now - self._ticked, MAX_STEP_S)
        self._ticked = now
        return self._time

    def _send(self, frame: bytes) -> None:
        self.client.send_frame(frame)
        self._frame, self._sent = frame, _now()

    async def _show(self, frame: bytes, fps: float) -> None:
        """Send a frame if it's news or time to repeat it, then wait for the next one's turn."""
        if frame != self._frame or _now() - self._sent >= REPEAT_S:
            self._send(frame)
        now, period = _now(), 1.0 / fps
        self._next = max(self._next + period, now + period / 2)
        await asyncio.sleep(self._next - now)

    async def _leave(self) -> None:
        """Have WLED know what shows, and only then go on by itself, unless there's a command."""
        misses = 0
        while not self._news.is_set():
            try:
                await self._tell()
            except WledError:
                misses += 1
                if misses >= MAX_MISSES:
                    raise
                self._send(self._frame)
                await _happens(self._news, POLL_S)
            else:
                if any(self._frame) and not self._yielded:
                    await self._rest()
                if not self._news.is_set():
                    await self._end_stream()
                return

    async def _tell(self) -> None:
        strip = self._strip
        if self._yielded:
            await asyncio.sleep(self._sent + SETTLE_S - _now())
            state: Json = {"lor": 1}  # shows what someone else set
        elif any(self._frame):
            state = strip.colors(self._frame)
        else:
            self._ready = False
            state = strip.off(self._within(self.usual))
        await self.client.post(state, POST_TIMEOUT_S)

    async def _rest(self) -> None:
        """Repeat the picture for a while, unless there's a command."""
        async with _meanwhile(self._confirm()) as confirming:
            end = _now() + REST_S
            while _now() < end or not confirming.done():
                if await _happens(self._news, REPEAT_S):
                    return
                self._send(self._frame)
            with contextlib.suppress(WledError):
                await confirming

    async def _end_stream(self) -> None:
        if self._yielded:
            return
        self.client.end_stream()
        if isinstance(self._after, dict):  # an effect, which only WLED can fade
            await asyncio.sleep(SETTLE_S)
            bri = min(self._strip.bri, round(self._maximum.goal))
            body = {**self._after, "bri": bri, "tt": 7, "bs": 0}
            await self.client.post(body, POST_TIMEOUT_S)
