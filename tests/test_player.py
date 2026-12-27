"""Tests for drawing on a (fake) WLED device."""

import asyncio
from collections.abc import Callable
import contextlib
from functools import partial
import itertools
import time
from typing import Any

import pytest

from custom_components.wled_bedroom_cove_light import fade, player
from custom_components.wled_bedroom_cove_light.dimmer import closest, warm
from custom_components.wled_bedroom_cove_light.picture import Segment
from custom_components.wled_bedroom_cove_light.player import Outcome, Player, RunSpec
from custom_components.wled_bedroom_cove_light.sunrise import Params, Renderer
from custom_components.wled_bedroom_cove_light.wled import WledError, WledNotLive

from . import conftest
from .conftest import GAMMA, LEVELS, STATE, FakeWled, holding, plain

DARK = bytes(32)
FULL = bytes([255] * 32)
HALF = int(closest(128, LEVELS))
RED = [{"id": i, "fx": 0, "col": [[200, 0, 0, 0]]} for i in (0, 1)]
QUICK = {
    fade: {"ON_S": 0.2, "OFF_S": 0.3, "STEP_S": 0.15, "SPAN_S": 0.1},
    player: {
        "REST_S": 0.1,
        "KEEPALIVE_S": 0.1,
        "SETTLE_S": 0.03,
        "EFFECT_OFF_S": 0.02,
        "POLL_S": 0.05,
    },
}


def white(level: float) -> bytes:
    """Warm white, as close to a level as WLED's gamma allows."""
    return warm([Segment(0, 4), Segment(4, 4)], closest(level, LEVELS), 32)


def sunrise(peak: float = 1.0) -> Callable[..., Renderer]:
    """A sunrise up to a peak."""
    return partial(Renderer, Params(peak=peak))


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fades that don't keep the tests waiting."""
    for module, times in QUICK.items():
        for name, seconds in times.items():
            monkeypatch.setattr(module, name, seconds)


class Draw:
    """A player at work on the fake device, with what it reported."""

    def __init__(self, wled: FakeWled, maximum: int = 255, usual: float = 139) -> None:
        """Take the strip as it is."""
        self.wled = wled
        self.live = 0
        self.progress: list[float] = []
        self.ended: list[Outcome] = []
        self.player = Player(
            wled.client(),
            wled.strip,
            maximum=maximum,
            usual=usual,
            on_live=self.went_live,
            on_progress=self.progress.append,
            on_end=self.ended.append,
        )
        self.task: asyncio.Task[None] | None = None

    def went_live(self) -> None:
        """Count how often that's reported."""
        self.live += 1

    def start(self) -> asyncio.Task[None]:
        """Run in the background, until the test is over at the latest."""
        if self.task is None:
            self.task = asyncio.create_task(self.player.run())
            self.wled.tasks.append(self.task)
        return self.task

    async def shows(self, picture: bytes, off: int = 0) -> None:
        """Wait until the light shows a picture, and WLED would go on with it by itself."""
        task = self.start()

        def there() -> bool:
            shown = self.wled.lit[-1:]
            if not task.done():
                shown.append(self.wled.strip.picture)
            return bool(self.wled.lit) and all(
                abs(a - b) <= off
                for s in shown
                for a, b in zip(s, picture, strict=True)
            )

        await asyncio.sleep(0.05)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(3):
                while not there():
                    await asyncio.sleep(0.01)
        assert there()

    async def over(self) -> None:
        """Wait until the player is done with the light."""
        async with asyncio.timeout(5):
            await self.start()
        await asyncio.sleep(0.05)

    async def fade(self, level: float) -> None:
        """Fade, and wait until it's there."""
        self.player.fade(level)
        await (self.shows(white(level)) if level else self.over())

    def play(self, peak: float = 1.0, **spec: Any) -> None:
        """Start a sunrise."""
        self.player.play(sunrise(peak), RunSpec(fps=50, **spec))
        self.start()


def levels(wled: FakeWled) -> list[int]:
    """The light of every picture."""
    return [sum(picture) for picture in wled.lit]


def is_steady(values: list[int]) -> bool:
    """Whether the light only went one way."""
    return values in (sorted(values), sorted(values, reverse=True))


async def test_turns_on(wled: FakeWled) -> None:
    """From off to warm white, which stays a stream, while WLED knows it too."""
    draw = Draw(wled)
    await draw.fade(139)
    assert is_steady(levels(wled))
    assert any(p[3] < p[7] > 0 for p in wled.lit)  # the middle comes first
    dark, known = ([(s["fx"], *s["col"][0]) for s in p["seg"][:2]] for p in wled.posts)
    assert dark == [(0, 0, 0, 0, 0)] * 2 != known  # nothing old may show
    assert wled.state["on"] and wled.state["bri"] == 255 and wled.state["lor"] == 0
    assert all(s["fx"] == 0 and s["col"][0][:3] == [0] * 3 for s in wled.state["seg"])
    await asyncio.sleep(0.05)
    assert wled.live and draw.live == 1 and not wled.exposed


async def test_the_picture_is_repeated(wled: FakeWled) -> None:
    """WLED stays in live mode while nothing changes, and hears nothing else."""
    await Draw(wled).fade(139)
    await asyncio.sleep(0.05)
    posts, packets = len(wled.posts), len(wled.packets)
    await asyncio.sleep(0.55)
    assert 4 <= len(wled.packets) - packets <= 6 and len(wled.posts) == posts
    assert {p[10:] for p in wled.packets[packets:]} == {white(139)}


async def test_changes_brightness_right_away(wled: FakeWled) -> None:
    """The next fade goes on in the same stream; WLED gets to know where it led."""
    draw = Draw(wled)
    await draw.fade(139)
    wled.posts, wled.lit = [], wled.lit[-1:]
    await draw.fade(20)
    assert [set(p) for p in wled.posts] == [{"on", "bri", "tt", "lor", "nl", "seg"}]
    assert is_steady(levels(wled)) and len({*wled.lit}) > 8 and not wled.exposed


async def test_the_same_command_again(wled: FakeWled) -> None:
    """It changes nothing, but WLED is told again, in case it was missed."""
    draw = Draw(wled)
    await draw.fade(139)
    wled.lit = wled.lit[-1:]
    wled.state["on"] = False
    await draw.fade(139)
    assert {*wled.lit} == {white(139)} and wled.state["on"] and not wled.exposed


async def test_the_smallest_change(wled: FakeWled) -> None:
    """Even one that's over as soon as it starts gets drawn."""
    level = next(v for v in LEVELS if v > 200)
    wled.become(plain(0, 0, 0, 255, bri=int(level) - 1))
    assert wled.lit[-1] != white(level)
    await Draw(wled).fade(level)


async def test_ends_a_nightlight(wled: FakeWled) -> None:
    """WLED would go on dimming the light by itself."""
    wled.become({**plain(0, 0, 0, 255), "nl": {"on": True}})
    await Draw(wled).fade(20)
    assert wled.state["nl"] == {"on": False}


@pytest.mark.parametrize("start", [0, 0.25, 0.5, 1, 2.5, 20])
@pytest.mark.parametrize("goal", [0, 0.25, 0.5, 1, 1.5, 20])
async def test_dimmest_steps(wled: FakeWled, start: float, goal: float) -> None:
    """WLED knows how to hold them all by itself, and no pixel flickers on the way."""
    draw = Draw(wled)
    if start:
        await draw.fade(start)
    wled.lit = wled.lit[-1:]
    await draw.fade(goal)
    assert wled.lit[-1] == white(goal) and not wled.strip.effect
    assert goal == 0 or wled.strip.picture == white(goal)
    assert wled.live is (goal > 0) and wled.state["lor"] == 0 and not wled.exposed
    for pixel in range(3, 32, 4):
        assert is_steady([picture[pixel] for picture in wled.lit])


async def test_half_a_strip_with_grouped_pixels(wled: FakeWled) -> None:
    """Only the step that needs single pixels changes how WLED groups and colors them."""
    kept = {"grp": 2, "of": 1, "pal": 5}
    state = holding(100)
    state["seg"][1].update(kept)
    wled.become(state)
    draw = Draw(wled)
    await draw.fade(0.5)
    assert kept.items() <= wled.state["seg"][1].items()
    await draw.fade(0.25)
    assert [wled.state["seg"][1][k] for k in kept] == [1, 0, 0]
    assert is_steady(levels(wled))


async def test_turns_off(wled: FakeWled) -> None:
    """Off ends the stream in the dark, and WLED would turn on again as usual."""
    wled.become(plain(0, 0, 0, 255, bri=139))
    draw = Draw(wled, usual=20)
    draw.player.usual = 139
    await draw.fade(0)
    assert wled.lit[0][3] == 139 and wled.lit[-1] == DARK
    assert is_steady(levels(wled)) and len({*wled.lit}) > 8
    assert not wled.live and not wled.state["on"] and wled.state["bri"] == 255
    assert wled.exposed == ["start"]  # as it was on by itself
    assert wled.strip.effect is False
    wled.state["on"] = True
    assert wled.strip.picture == white(139)


async def test_the_newest_command_wins(wled: FakeWled) -> None:
    """Commands while it draws change where it leads, without starting over."""
    draw = Draw(wled)
    draw.player.fade(255)
    draw.start()
    for level in (3, 200, 0, 60):
        await asyncio.sleep(0.08)
        draw.player.fade(level)
    await draw.shows(white(60))
    assert draw.player.goal == white(60)[3]
    assert len(wled.posts) == 2 and not wled.exposed


async def test_a_late_frame_is_no_jump(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Home Assistant is busy for a moment, the fade waits and then goes on."""
    monkeypatch.setattr(fade, "STEP_S", 0.8)
    draw = Draw(wled)
    await draw.fade(20)
    wled.lit = wled.lit[-1:]
    draw.player.fade(200)
    for _ in range(3):
        await asyncio.sleep(0.1)
        time.sleep(0.2)  # noqa: ASYNC251
    await draw.shows(white(200))
    eye = [(light / 510) ** (1 / 2.2) for light in levels(wled)]
    assert max(b - a for a, b in itertools.pairwise(eye)) < 0.2 * (eye[-1] - eye[0])


@pytest.mark.parametrize("level", [0.25, 139])
async def test_goes_on_if_the_stream_breaks_off(wled: FakeWled, level: float) -> None:
    """WLED shows the same picture, from the first moment that nothing arrives any more."""
    draw = Draw(wled)
    await draw.fade(level)
    draw.player.client.close()
    wled.lit.clear()
    wled.lapse()
    await asyncio.sleep(0.05)
    assert not wled.live and set(wled.lit) == {white(level)}


@pytest.mark.parametrize("last", ["live", "tt"])
async def test_command_while_it_leaves(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    """On again just when WLED was told to be off, or to go back to an effect."""
    wled.become({**STATE, "on": True})
    draw = Draw(wled)
    post, late = draw.player.client.post, [60]

    async def interrupted(body: dict[str, Any], timeout: float | None = None) -> None:
        await post(body, timeout)
        if late and draw.ended and (body.get("tt") if last == "tt" else last in body):
            draw.player.fade(late.pop())

    monkeypatch.setattr(draw.player.client, "post", interrupted)
    draw.play(duration_s=0.05, hold_s=0.0)
    await draw.shows(white(60))
    assert not late and wled.state["on"] and wled.live and not wled.strip.effect


async def test_sunrise_stays(wled: FakeWled) -> None:
    """The light never gets dimmer, and it stays the same stream."""
    draw = Draw(wled)
    draw.play(duration_s=0.3)
    await draw.shows(FULL)
    assert draw.ended == [Outcome.COMPLETED]
    assert draw.progress[0] < 0.1 and draw.progress[-1] == 1.0
    assert wled.live and is_steady(levels(wled)) and not wled.exposed
    header = wled.packets[-1][:10]
    assert header[0] == 0x41 and header[2] == 0x1B and header[3] == 1
    assert int.from_bytes(header[4:8]) == 0 and int.from_bytes(header[8:10]) == 32


async def test_wled_knows_a_partial_peak(wled: FakeWled) -> None:
    """Its plain color looks like the peak, through gamma."""
    draw = Draw(wled)
    draw.play(peak=0.5, duration_s=0.2)
    await draw.shows(bytes([128] * 32), off=1)


@pytest.mark.parametrize("level", [0.25, 1, 255])
async def test_sunrise_waits_for_the_dark(wled: FakeWled, level: float) -> None:
    """A light that's on fades out before the sun comes up."""
    draw = Draw(wled)
    await draw.fade(level)
    wled.lit = wled.lit[-1:]
    draw.play(duration_s=0.3)
    await draw.shows(FULL)
    dark = wled.lit.index(DARK)
    assert dark > 0 and draw.ended == [Outcome.COMPLETED] and not wled.exposed
    assert is_steady(levels(wled)[:dark]) and is_steady(levels(wled)[dark:])


@pytest.mark.parametrize(
    ("state", "ours"),
    [
        (plain(0, 0, 0, 0, on=False), False),
        (plain(0, 0, 0, 200), True),
        (plain(0, 0, 0, 255, bri=139), True),
        (plain(200, 200, 200, 200), False),
        (holding(0.25), True),
        (holding(1.5), True),
        ({**STATE, "on": True}, False),
    ],
)
async def test_stop_goes_back(
    wled: FakeWled, state: dict[str, Any], ours: bool
) -> None:
    """Stopping a sunrise brings back what showed before; WLED shows all but warm white by itself."""
    wled.become(state)
    before = wled.lit[-1]
    draw = Draw(wled)
    draw.play(duration_s=1)
    await asyncio.sleep(0.8)
    draw.player.stop()
    draw.player.stop()
    if not ours:
        await draw.over()
    await draw.shows(before, off=1 if max(before) > 2 else 0)
    assert draw.ended == [Outcome.STOPPED] and wled.state["on"] is state["on"]
    assert wled.live is ours
    assert wled.strip.effect is (state["seg"][0]["fx"] != 0 and state["on"])


async def test_nothing_gets_above_the_maximum(wled: FakeWled) -> None:
    """Not a sunrise, nor the way from it to warm white, nor a level that's too high."""
    draw = Draw(wled, HALF)
    draw.play(duration_s=0.3)
    await draw.shows(bytes([HALF] * 32))
    await draw.fade(HALF)
    draw.player.fade(255)
    assert draw.player.goal == HALF
    await draw.shows(white(HALF))
    assert max(max(picture) for picture in wled.lit) == HALF


@pytest.mark.parametrize(("usual", "level"), [(139, 100), (20, 20), (0.25, 0.25)])
async def test_wled_turns_on_within_the_maximum(
    wled: FakeWled, usual: float, level: float
) -> None:
    """The level left for WLED to turn on at by itself isn't above it either."""
    wled.become(plain(0, 0, 0, 200))
    await Draw(wled, 100, usual).fade(0)
    wled.state["on"] = True
    assert wled.strip.picture == white(level)


@pytest.mark.parametrize(
    ("state", "after"),
    [
        (plain(0, 0, 0, 255), white(HALF)),
        (plain(255, 180, 0, 0), bytes((HALF, 60, 0, 0)) * 8),
        (plain(170, 170, 170, 170), None),
        ({**plain(200, 90, 0, 0), "bri": 100}, None),
    ],
)
async def test_goes_back_within_the_maximum(
    wled: FakeWled, state: dict[str, Any], after: bytes | None
) -> None:
    """What was brighter than the maximum before a sunrise isn't anymore; the rest is as it was."""
    wled.become(state)
    expected = after or wled.lit[-1]
    draw = Draw(wled, HALF)
    draw.play(duration_s=0.1, hold_s=0.0)
    await asyncio.sleep(0.5)
    await draw.shows(expected, off=1)
    assert draw.ended == [Outcome.COMPLETED]


async def test_an_effect_goes_back_within_the_maximum(wled: FakeWled) -> None:
    """An effect may light up a channel as far as its brightness goes."""
    for bri, after in ((255, 100), (77, 77)):
        wled.become({**STATE, "on": True, "bri": bri})
        draw = Draw(wled, 100)
        draw.play(duration_s=0.1, hold_s=0.0)
        await draw.over()
        assert wled.strip.effect and wled.state["bri"] == after


async def test_new_maximum_during_a_sunrise(wled: FakeWled) -> None:
    """The sunrise goes on with its share of it, without a jump, up to the new end."""
    draw = Draw(wled)
    draw.play(duration_s=5, start_progress=0.85)
    await asyncio.sleep(0.3)
    before = len(wled.lit)
    draw.player.limit(HALF)
    await asyncio.sleep(0.4)
    lower = wled.lit[before - 1 :]
    assert max(lower[-1]) <= HALF < max(lower[0])
    for a, b in itertools.pairwise(lower):
        assert max(abs(x - y) for x, y in zip(a, b, strict=True)) < 60
    await draw.shows(bytes([HALF] * 32))
    assert draw.ended == [Outcome.COMPLETED]


async def test_new_maximum_at_the_very_end_of_a_sunrise(wled: FakeWled) -> None:
    """The sunrise isn't over before it's there."""
    draw = Draw(wled)

    def progress(p: float) -> None:
        if p == 1.0:
            draw.player.limit(HALF)

    draw.player = Player(wled.client(), wled.strip, on_progress=progress)
    draw.play(duration_s=0.2)
    await draw.shows(bytes([HALF] * 32))
    assert FULL in wled.lit


async def test_new_maximum_after_a_sunrise(wled: FakeWled) -> None:
    """The color that stayed follows, down and up."""
    wled.become(plain(255, 255, 255, 255))
    draw = Draw(wled)
    for maximum in (HALF, 255):
        wled.lit = wled.lit[-1:]
        draw.player.limit(maximum)
        await draw.shows(bytes([maximum] * 32))
        assert is_steady(levels(wled)) and len({*wled.lit}) > 5
    assert draw.ended == [] and wled.exposed == ["start"]


async def test_new_maximum_while_it_goes_back(wled: FakeWled) -> None:
    """It holds for what comes back after a sunrise, too."""
    wled.become({**STATE, "on": True, "bri": 200})
    draw = Draw(wled)
    draw.play(duration_s=60, start_progress=0.8)
    await asyncio.sleep(0.3)
    draw.player.stop()
    draw.player.limit(100)
    await draw.over()
    assert wled.strip.effect and wled.state["bri"] == 100


async def test_hold_then_go_back(wled: FakeWled) -> None:
    """With a hold, the end shows for a while before the light fades back."""
    draw = Draw(wled)
    draw.play(duration_s=0.2, hold_s=0.3)
    await draw.over()
    assert draw.ended == [Outcome.COMPLETED]
    assert FULL in wled.lit and wled.lit[-1] == DARK
    assert not wled.state["on"] and not wled.exposed


async def test_sunrise_again_before_it_went_back(wled: FakeWled) -> None:
    """A sunrise started while an effect is still on its way back returns to it later."""
    wled.become({**STATE, "on": True})
    draw = Draw(wled)
    draw.play(duration_s=60, start_progress=0.8)
    await asyncio.sleep(0.3)
    draw.player.stop()
    await asyncio.sleep(0.05)
    draw.play(duration_s=0.1, hold_s=0.0)
    await draw.over()
    assert wled.strip.effect and wled.state["bri"] == 77


async def test_second_sunrise_goes_back_to_the_first(wled: FakeWled) -> None:
    """What it goes back to is what showed just before, not what the light once was."""
    draw = Draw(wled)
    draw.play(duration_s=0.1)
    await draw.shows(FULL)
    await asyncio.sleep(0.05)
    draw.play(duration_s=60, start_progress=0.2)
    await asyncio.sleep(0.5)
    assert max(wled.lit[-1]) < 100
    draw.player.stop()
    await draw.over()
    assert draw.ended == [Outcome.COMPLETED, Outcome.STOPPED]
    assert wled.lit[-1] == FULL and not wled.live


async def test_a_brightness_ends_the_sunrise(wled: FakeWled) -> None:
    """The light goes from the sunrise's color to warm white without getting dark."""
    draw = Draw(wled)
    draw.play(duration_s=60, start_progress=0.8)
    await asyncio.sleep(0.3)
    assert not draw.player.warm and draw.player.level > 50
    lit = len(wled.lit)
    draw.player.fade(120)
    assert draw.player.warm and draw.ended == [Outcome.INTERRUPTED]
    await draw.shows(white(120))
    assert min(levels(wled)[lit:]) > 500 and not wled.exposed


async def test_off_while_an_effect_is_on_its_way_back(wled: FakeWled) -> None:
    """It stays off, as the last command says."""
    wled.become({**STATE, "on": True})
    draw = Draw(wled)
    draw.play(duration_s=60, start_progress=0.8)
    await asyncio.sleep(0.3)
    draw.player.stop()
    await asyncio.sleep(0.05)
    await draw.fade(0)
    assert wled.lit[-1] == DARK and not wled.state["on"]


async def test_a_brightness_before_the_sun_is_up(wled: FakeWled) -> None:
    """A sunrise that's still waiting for the dark is called off."""
    wled.become(plain(0, 0, 0, 255))
    draw = Draw(wled)
    draw.play(duration_s=60)
    await asyncio.sleep(0.05)
    draw.player.fade(200)
    await draw.shows(white(200))
    assert draw.ended == [Outcome.INTERRUPTED] and draw.progress == []
    assert DARK not in wled.lit


@pytest.mark.parametrize("sun", [None, 0.0, 0.5])
@pytest.mark.parametrize("quickly", [False, True])
async def test_someone_else_changes_the_light(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, sun: float | None, quickly: bool
) -> None:
    """A change from elsewhere ends the stream and is kept; it shows sooner if anyone says so."""
    monkeypatch.setattr(player, "WATCH_S", 5 if quickly else 0.3)
    monkeypatch.setattr(player, "SETTLE_S", 0.06)
    monkeypatch.setattr(conftest, "SHOW_S", 0.035)  # a slow network
    draw = Draw(wled)
    if sun is None:
        await draw.fade(139)
    else:
        draw.play(duration_s=20 if sun else 3600, start_progress=sun)
        await asyncio.sleep(0.2)
    await asyncio.sleep(0.05)
    assert GAMMA is not None
    red = bytes((GAMMA[200], 0, 0, 0)) * 8
    wled.lit = wled.lit[-1:]
    wled.state.update(plain(200, 0, 0, 0))
    if quickly:
        await asyncio.sleep(0.1)
        assert not draw.start().done()
        draw.player.look()
        async with asyncio.timeout(0.2):
            await draw.start()
    await draw.over()
    assert wled.lit[-1] == red and not wled.exposed
    assert sun == 0.0 or DARK not in wled.lit
    wled.lapse()
    assert wled.lit[-1] == red and not wled.live and wled.state["lor"] == 0
    assert draw.ended == ([] if sun is None else [Outcome.INTERRUPTED])


@pytest.mark.parametrize("change", [{"on": False}, {"bri": 9}, {"seg": RED}])
async def test_someone_else_right_after_a_change(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    """Just when WLED got to know the picture, a change from elsewhere isn't taken for it."""
    draw = Draw(wled)
    other, tell = wled.client(), draw.player.client.post

    async def post(body: dict[str, Any], timeout: float | None = None) -> None:
        await tell(body, timeout)
        if len(wled.posts) == 2:
            await other.post(change)

    monkeypatch.setattr(draw.player.client, "post", post)
    draw.player.fade(139)
    await draw.over()
    assert change.items() <= wled.posts[-2].items()
    assert wled.lit[-1] == wled.strip.picture != white(139)


async def test_command_after_someone_else(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that comes just as WLED gets the light back takes it again."""
    draw = Draw(wled)
    await draw.fade(139)
    post = draw.player.client.post

    async def busy(body: dict[str, Any], timeout: float | None = None) -> None:
        await post(body, timeout)
        if body == {"lor": 1}:
            draw.player.fade(60)

    monkeypatch.setattr(draw.player.client, "post", busy)
    await asyncio.sleep(0.05)
    wled.state.update(plain(200, 0, 0, 0))
    draw.player.look()
    await draw.shows(white(60))
    assert {"lor": 1} in wled.posts and wled.live and wled.state["lor"] == 0


@pytest.mark.parametrize("sun", [False, True])
async def test_stream_never_arrives(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, sun: bool
) -> None:
    """If WLED never goes live, that's an error; a sunrise goes back, a brightness shows anyway."""
    wled.info["live"] = False
    draw = Draw(wled)
    monkeypatch.setattr(draw.player.client, "send_frame", lambda frame: None)
    if sun:
        draw.play(duration_s=60)
    else:
        draw.player.fade(139)
    with pytest.raises(WledNotLive):
        await draw.over()
    await asyncio.sleep(0.05)
    assert draw.live == 0 and draw.ended == ([Outcome.ERROR] if sun else [])
    assert wled.state["on"] is not sun and wled.state["lor"] == 0
    assert wled.lit[-1] == (DARK if sun else white(139))


@pytest.mark.parametrize("sun", [False, True])
async def test_device_goes_away(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, sun: bool
) -> None:
    """Checks that keep failing end the stream."""
    monkeypatch.setattr(player, "MAX_MISSES", 3)
    draw = Draw(wled)
    if sun:
        draw.play(duration_s=60)
        await asyncio.sleep(0.2)
    else:
        await draw.fade(139)
    await wled.server.close()
    draw.player.look()
    with pytest.raises(WledError):
        await draw.over()
    assert draw.ended == ([Outcome.ERROR] if sun else [])


async def test_cancelling_leaves_the_light_in_order(wled: FakeWled) -> None:
    """When Home Assistant stops, a fade jumps to its end and a sunrise goes back."""
    for ask, goal in (
        (lambda p: p.fade(0.25), white(0.25)),
        (lambda p: p.fade(200), white(200)),
        (lambda p: p.play(sunrise(), RunSpec(duration_s=60)), white(200)),
        (lambda p: p.fade(0), DARK),
    ):
        draw = Draw(wled)
        ask(draw.player)
        task = draw.start()
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        assert wled.lit[-1] == goal and "end" not in wled.exposed
        wled.lapse()
        assert wled.lit[-1] == goal and not wled.live and wled.state["lor"] == 0


@pytest.mark.parametrize("level", [0, 60])
async def test_a_lost_answer_is_tried_again(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, level: float
) -> None:
    """WLED gets to know in the end, and the stream goes on until then."""
    draw = Draw(wled)
    await draw.fade(120)
    wled.lit = wled.lit[-1:]
    post, misses = draw.player.client.post, [1, 1]

    async def flaky(body: dict[str, Any], timeout: float | None = None) -> None:
        if misses:
            misses.pop()
            raise WledError
        await post(body, timeout)

    monkeypatch.setattr(draw.player.client, "post", flaky)
    packets = len(wled.packets)
    await draw.fade(level)
    assert not misses and is_steady(levels(wled)) and not wled.exposed
    assert {p[10:] for p in wled.packets[packets:][-3:]} == {white(level)}


async def test_stays_dark_while_wled_is_slow(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It wouldn't, if WLED went back to the colors it has before it knows that it's off."""
    monkeypatch.setattr(conftest, "REALTIME_S", 0.6)
    draw = Draw(wled)
    await draw.fade(120)
    post, misses = draw.player.client.post, [1, 1]

    async def slow(body: dict[str, Any], timeout: float | None = None) -> None:
        if misses:
            misses.pop()
            await asyncio.sleep(0.4)
            raise WledError
        await post(body, timeout)

    monkeypatch.setattr(draw.player.client, "post", slow)
    wled.lit = wled.lit[-1:]
    await draw.fade(0)
    assert is_steady(levels(wled)) and wled.lit[-1] == DARK and not wled.state["on"]


async def test_gives_up_when_the_answers_stay_away(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A light that can't be told that it's off is an error."""
    monkeypatch.setattr(player, "MAX_MISSES", 5)
    draw = Draw(wled)
    await draw.fade(120)
    tried = []

    async def dead(body: dict[str, Any], timeout: float | None = None) -> None:
        tried.append(body)
        raise WledError

    monkeypatch.setattr(draw.player.client, "post", dead)
    with pytest.raises(WledError):
        await draw.fade(0)
    assert len(tried) == 5 + 1


async def test_nothing_to_do(wled: FakeWled) -> None:
    """A player nobody asked for anything leaves WLED alone."""
    await Draw(wled).player.run()
    assert wled.posts == [] and wled.packets == []
