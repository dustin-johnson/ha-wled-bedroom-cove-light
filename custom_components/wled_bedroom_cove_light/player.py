"""Owns a WLED strip while it's lit from here, and streams fades and animations to it over DDP."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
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
MAX_STEP_S = 0.04  # how far a frame goes on from the last one, however late it is
REST_S = 1.5  # after the last change, until WLED gets to know the picture
KEEPALIVE_S = 0.5  # WLED leaves live mode after its realtime timeout (2.5 s by default)
SETTLE_S = 0.1  # time for the last frame to arrive and show
EFFECT_OFF_S = 0.8  # time for WLED to fade out an effect
POST_TIMEOUT_S = (
    2.0  # shorter than the realtime timeout, so the picture outlives a lost answer
)
WATCH_S = 10.0  # how often to check whether someone else changed the light
POLL_S = 2.0  # and while WLED isn't live yet, or didn't answer
POLL_TIMEOUT_S = 1.0
MAX_MISSES = 30  # a minute or two of an unreachable device end the stream
LIVE_CHECKS = 3  # polls without WLED entering live mode before giving up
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
    """One turn at the strip, from taking it over as it is until it's off or someone else changes it.

    WLED may show a wrong picture for a moment when it changes between its own colors and a stream.
    So the strip gets a single stream for as long as it's lit.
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
        self._fade = self._still()
        self._playing: _Playing | None = None
        self._before: Json | float = 0.0  # what a stopped animation goes back to
        self._after: Json | None = None  # what WLED shows once the strip is dark
        self._news = asyncio.Event()  # a command
        self._look = asyncio.Event()  # a reason to check on WLED
        self._live = False
        self._confirmed = False  # by WLED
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
        return self._playing is None and self._fade.on is not None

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

    def look(self) -> None:
        """Check now whether someone else changed the light."""
        self._look.set()

    async def run(self) -> None:
        """Draw for as long as the strip is lit; cancelling leaves it in order first."""
        misses = 0
        try:
            await self.client.open_stream()
            if self._strip.effect:  # only WLED can fade its effects
                await self.client.post({"on": False, "tt": 7, "bs": 0})
                await asyncio.sleep(EFFECT_OFF_S)
            while self._news.is_set():
                await self._enter()
                await self._draw()
                try:
                    await self._leave()
                    misses = 0
                except WledError:
                    misses += 1
                    if misses >= MAX_MISSES:
                        raise
                    await asyncio.sleep(SETTLE_S)
                    self._send(self._frame)
                    self._news.set()
        except BaseException as err:
            cancelled = isinstance(err, asyncio.CancelledError)
            self._end(Outcome.STOPPED if cancelled else Outcome.ERROR, back=True)
            self._frame = self._fade.frame(self._time + 60.0)
            with contextlib.suppress(WledError, TimeoutError):
                async with asyncio.timeout(RESTORE_TIMEOUT_S):
                    await self._leave()
            raise
        finally:
            self.client.close()

    def _still(self) -> Fade:
        return Fade(self._segments, self._frame, self._weights, self._maximum.goal)

    def _ask(self, level: float) -> None:
        self._fade.aim(self._strip.reachable(self._within(level)), self._time)
        self._news.set()

    def _within(self, level: float) -> float:
        return min(level, self._maximum.goal)

    def _end(self, outcome: Outcome, *, back: bool = False) -> None:
        playing, self._playing = self._playing, None
        if playing is not None:
            if playing.began:
                self._fade = self._still()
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
            await self.client.post(self._strip.colors(self._frame))
            self._live, self._sent, self._ticked = True, -math.inf, _now()

    async def _draw(self) -> None:
        """Draw until it's dark and nobody asks for more, or someone else changes the light."""
        while not self._yielded:
            self._news.clear()
            if not self._settled:
                await self._show(self._fade.frame(self._tick()), FADE_FPS)
            elif self._playing is not None:
                await self._animate(self._playing)
            elif any(self._frame):
                await self._hold()
            else:
                return

    @property
    def _settled(self) -> bool:
        """Whether the strip shows the end of the fade."""
        time = self._time
        return self._fade.done(time) and self._fade.frame(time) == self._frame

    async def _hold(self) -> None:
        """Repeat the picture until there's a command, or someone else changes the light."""

        async def keep() -> None:
            await asyncio.sleep(REST_S)
            await self._watch(self._frame)

        async with _meanwhile(keep()) as keeping, _meanwhile(self._news.wait()) as news:
            while not (keeping.done() or news.done()):
                self._send(self._frame)
                await asyncio.wait(
                    (keeping, news),
                    timeout=KEEPALIVE_S,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if not news.done():
                await keeping
                self._yielded = True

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
                    self._yielded = True
                elif p >= 1.0 and maximum == self._maximum.goal:
                    top = top or now
                    if now - top >= (spec.hold_s or 0.0):
                        self._end(Outcome.COMPLETED, back=spec.hold_s is not None)

    async def _watch(self, picture: bytes | None = None) -> None:
        """Check on WLED until someone else changes the light.

        First it gets to know the picture that's streamed, to go on with if the stream breaks off.
        """
        seen: tuple[Any, ...] | None = None
        misses = checks = 0
        while True:
            self._look.clear()
            try:
                if picture is not None:
                    await self.client.post(self._strip.colors(picture), POST_TIMEOUT_S)
                state = await self.client.state(timeout=POLL_TIMEOUT_S)
                if picture is not None:
                    self._strip = self._strip.now(state)
                    if not self._strip.shows(picture):
                        return
                    picture = None
                if not self._confirmed:
                    info = await self.client.info(timeout=POLL_TIMEOUT_S)
                    checks += 1
                    if info.get("live"):
                        self._confirmed = True
                        self._on_live()
                misses = 0
            except WledError:
                misses += 1
                if misses >= MAX_MISSES:
                    raise
            else:
                if not self._confirmed and checks >= LIVE_CHECKS:
                    self._live = False
                    raise WledNotLive(
                        f"{self.client.host} isn't receiving the realtime stream "
                        f"(DDP, UDP port {self.client.ddp_port})"
                    )
                seen = seen or _signature(state)
                if _signature(state) != seen:
                    return
            sure = self._confirmed and not misses
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(WATCH_S if sure else POLL_S):
                    await self._look.wait()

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
        """Send a frame if it's news or WLED would stop waiting, then wait for the next one's turn."""
        if frame != self._frame or _now() - self._sent >= KEEPALIVE_S:
            self._send(frame)
        now, period = _now(), 1.0 / fps
        self._next = max(self._next + period, now + period / 2)
        await asyncio.sleep(self._next - now)

    async def _leave(self) -> None:
        """Let WLED go on by itself, without a wrong picture in between."""
        post, strip = partial(self.client.post, timeout=POST_TIMEOUT_S), self._strip
        if self._yielded or any(self._frame):
            if not self._yielded:
                await post(strip.colors(self._frame))
            if self._live:
                await asyncio.sleep(self._sent + SETTLE_S - _now())
                await post({"lor": 1})  # its own colors, until live mode times out
            self._live = self._yielded = False
        else:
            await post(strip.off(self._within(self.usual)))
            self._live = False
            if self._after is not None:
                bri = strip.bri_within(self._maximum.goal)
                await post({**self._after, "bri": bri, "tt": 7, "bs": 0})
