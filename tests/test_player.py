"""Tests for drawing on a (fake) WLED device."""

import asyncio
from collections.abc import Callable
from functools import partial
import itertools
from typing import Any

import pytest

from custom_components.wled_bedroom_cove_light import fade, player
from custom_components.wled_bedroom_cove_light.dimmer import closest, warm
from custom_components.wled_bedroom_cove_light.picture import Segment
from custom_components.wled_bedroom_cove_light.player import Outcome, Player, RunSpec
from custom_components.wled_bedroom_cove_light.sunrise import Params, Renderer
from custom_components.wled_bedroom_cove_light.wled import WledError, WledNotLive

from .conftest import LEVELS, STATE, FakeWled, holding, plain

DARK = bytes(32)
HALF = int(closest(128, LEVELS))
QUICK = {
    fade: {"ON_S": 0.2, "OFF_S": 0.3, "STEP_S": 0.15, "SPAN_S": 0.1},
    player: {"LINGER_S": 0.15, "SETTLE_S": 0.06, "EFFECT_OFF_S": 0.02},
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
        self.progress: list[float] = []
        self.ended: list[Outcome] = []
        self.player = Player(
            wled.client(),
            wled.strip,
            maximum=maximum,
            usual=usual,
            on_progress=self.progress.append,
            on_end=self.ended.append,
        )

    def start(self) -> asyncio.Task[None]:
        """Run in the background."""
        return asyncio.create_task(self.player.run())

    async def fade(self, level: float) -> None:
        """Fade and wait until WLED has the light back."""
        self.player.fade(level)
        await self.player.run()
        await asyncio.sleep(0.05)

    async def play(self, peak: float = 1.0, **spec: Any) -> None:
        """Play a sunrise to its end."""
        self.player.play(sunrise(peak), RunSpec(fps=50, **spec))
        await self.player.run()
        await asyncio.sleep(0.05)


def levels(wled: FakeWled) -> list[int]:
    """The light of every picture."""
    return [sum(picture) for picture in wled.lit]


def is_steady(values: list[int]) -> bool:
    """Whether the light only went one way."""
    return values in (sorted(values), sorted(values, reverse=True))


async def test_turns_on(wled: FakeWled) -> None:
    """From off to warm white, which WLED then holds as a plain color."""
    await Draw(wled).fade(139)
    assert wled.lit[-1] == white(139) and is_steady(levels(wled))
    assert any(p[3] < p[7] > 0 for p in wled.lit)  # the middle comes first
    assert not wled.live and wled.state["on"] and wled.state["bri"] == 255
    assert wled.state["lor"] == 0
    assert all(s["fx"] == 0 and s["col"][0][:3] == [0] * 3 for s in wled.state["seg"])


async def test_changes_brightness_right_away(wled: FakeWled) -> None:
    """Where it left the light, the next fade starts without telling WLED first."""
    await Draw(wled).fade(139)
    wled.posts, wled.lit = [], wled.lit[-1:]
    await Draw(wled).fade(20)
    assert [set(p) for p in wled.posts] == [
        {"on", "bri", "tt", "lor", "seg"},
        {"lor"},
        {"lor", "live"},
    ]
    assert wled.lit[0] == white(139) and wled.lit[-1] == white(20)
    assert is_steady(levels(wled)) and len({*wled.lit}) > 8


@pytest.mark.parametrize("start", [0, 0.25, 0.5, 1, 2.5, 20])
@pytest.mark.parametrize("goal", [0, 0.25, 0.5, 1, 1.5, 20])
async def test_dimmest_steps(wled: FakeWled, start: float, goal: float) -> None:
    """WLED holds them all by itself, and no pixel flickers on the way."""
    await Draw(wled).fade(start)
    assert wled.lit[-1] == white(start)
    wled.lit = wled.lit[-1:]
    await Draw(wled).fade(goal)
    assert wled.lit[-1] == wled.strip.picture == white(goal)
    assert not wled.live and wled.state["lor"] == 0 and not wled.strip.effect
    for pixel in range(3, 32, 4):
        assert is_steady([picture[pixel] for picture in wled.lit])


async def test_half_a_strip_with_grouped_pixels(wled: FakeWled) -> None:
    """Only the step that needs single pixels changes how WLED groups and colors them."""
    kept = {"grp": 2, "of": 1, "pal": 5}
    state = holding(100)
    state["seg"][1].update(kept)
    wled.become(state)
    await Draw(wled).fade(0.5)
    assert kept.items() <= wled.state["seg"][1].items()
    assert wled.lit[-1] == white(0.5)
    await Draw(wled).fade(0.25)
    assert [wled.state["seg"][1][k] for k in kept] == [1, 0, 0]
    assert wled.lit[-1] == white(0.25)
    assert is_steady(levels(wled))


async def test_turns_off(wled: FakeWled) -> None:
    """Off ends the stream in the dark, and WLED would turn on again as usual."""
    wled.become(plain(0, 0, 0, 255, bri=139))
    await Draw(wled).fade(0)
    assert wled.lit[0][3] == 139 and wled.lit[-1] == DARK
    assert is_steady(levels(wled)) and len({*wled.lit}) > 8
    assert not wled.live and not wled.state["on"] and wled.state["bri"] == 255
    assert wled.strip.effect is False
    wled.state["on"] = True
    assert wled.strip.picture == white(139)


async def test_the_newest_command_wins(wled: FakeWled) -> None:
    """Commands while it draws change where it leads, without starting over."""
    draw = Draw(wled)
    draw.player.fade(255)
    task = draw.start()
    for level in (3, 200, 0, 60):
        await asyncio.sleep(0.08)
        draw.player.fade(level)
    await task
    await asyncio.sleep(0.05)
    assert wled.lit[-1] == white(60) and draw.player.goal == white(60)[3]
    assert sum("live" in post for post in wled.posts) == 1


@pytest.mark.parametrize("last", [{"seg"}, {"lor"}, {"lor", "live"}])
async def test_command_while_it_hands_over(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, last: set[str]
) -> None:
    """A command during any step of leaving goes on from there, without a wrong picture."""
    wled.become(plain(0, 0, 0, 255))
    draw = Draw(wled)
    post, late = draw.player.client.post, [60]

    async def interrupted(body: dict[str, Any], timeout: float | None = None) -> None:
        await post(body, timeout)
        if late and body.keys() - {"on", "bri", "tt", "lor"} == last - {"lor"}:
            draw.player.fade(late.pop())

    monkeypatch.setattr(draw.player.client, "post", interrupted)
    await draw.fade(120)
    assert wled.lit[-1] == white(60) and not wled.live and wled.state["lor"] == 0
    assert is_steady(levels(wled)) and not late


async def test_command_while_it_turns_off(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On again just when WLED was told to be off."""
    wled.become(plain(0, 0, 0, 255))
    draw = Draw(wled)
    post, late = draw.player.client.post, [60]

    async def interrupted(body: dict[str, Any], timeout: float | None = None) -> None:
        await post(body, timeout)
        if late and "live" in body:
            draw.player.fade(late.pop())

    monkeypatch.setattr(draw.player.client, "post", interrupted)
    await draw.fade(0)
    assert DARK in wled.lit and wled.lit[-1] == white(60) and wled.state["on"]


async def test_sunrise_hands_over_without_a_flicker(wled: FakeWled) -> None:
    """The light never gets dimmer, not even for the frame where WLED takes over."""
    draw = Draw(wled)
    await draw.play(duration_s=0.3)
    assert draw.ended == [Outcome.COMPLETED]
    assert draw.progress[0] < 0.1 and draw.progress[-1] == 1.0
    assert not wled.live and wled.lit[-1] == bytes([255] * 32)
    assert is_steady(levels(wled))
    header = wled.packets[-1][:10]
    assert header[0] == 0x41 and header[2] == 0x1B and header[3] == 1
    assert int.from_bytes(header[4:8]) == 0 and int.from_bytes(header[8:10]) == 32


async def test_partial_peak_hands_over_through_gamma(wled: FakeWled) -> None:
    """WLED's plain color looks like the peak."""
    await Draw(wled).play(peak=0.5, duration_s=0.2)
    assert all(abs(v - 128) <= 1 for v in wled.lit[-1])


async def test_sunrise_waits_for_the_dark(wled: FakeWled) -> None:
    """A light that's on fades out before the sun comes up."""
    wled.become(plain(0, 0, 0, 255))
    draw = Draw(wled)
    await draw.play(duration_s=0.3)
    dark = wled.lit.index(DARK)
    assert (
        dark > 5 and is_steady(levels(wled)[:dark]) and is_steady(levels(wled)[dark:])
    )
    assert draw.ended == [Outcome.COMPLETED]


@pytest.mark.parametrize(
    "state",
    [
        plain(0, 0, 0, 0, on=False),
        plain(0, 0, 0, 200),
        plain(0, 0, 0, 255, bri=139),
        plain(200, 200, 200, 200),
        holding(0.25),
        holding(1.5),
        {**STATE, "on": True},
    ],
)
async def test_stop_goes_back(wled: FakeWled, state: dict[str, Any]) -> None:
    """Stopping a sunrise brings back what showed before, whatever that was."""
    wled.become(state)
    before = wled.lit[-1]
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=1))
    task = draw.start()
    await asyncio.sleep(0.8)
    draw.player.stop()
    draw.player.stop()
    await task
    await asyncio.sleep(0.05)
    assert draw.ended == [Outcome.STOPPED]
    assert not wled.live and wled.state["on"] is state["on"]
    assert all(abs(a - b) <= 1 for a, b in zip(wled.lit[-1], before, strict=True))
    assert wled.strip.effect is (state["seg"][0]["fx"] != 0 and state["on"])
    assert max(before) > 2 or wled.lit[-1] == before


async def test_nothing_gets_above_the_maximum(wled: FakeWled) -> None:
    """Not a sunrise, nor the way from it to warm white, nor a level that's too high."""
    draw = Draw(wled, HALF)
    await draw.play(duration_s=0.3)
    assert wled.lit[-1] == bytes([HALF] * 32)
    draw = Draw(wled, HALF)
    await draw.fade(255)
    assert wled.lit[-1] == white(HALF) and draw.player.goal == HALF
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
    await Draw(wled, HALF).play(duration_s=0.1, hold_s=0.0)
    assert all(abs(a - b) <= 1 for a, b in zip(wled.lit[-1], expected, strict=True))


async def test_an_effect_goes_back_within_the_maximum(wled: FakeWled) -> None:
    """An effect may light up a channel as far as its brightness goes."""
    for bri, after in ((255, 100), (77, 77)):
        wled.become({**STATE, "on": True, "bri": bri})
        await Draw(wled, 100).play(duration_s=0.1, hold_s=0.0)
        assert wled.strip.effect and wled.state["bri"] == after


async def test_new_maximum_during_a_sunrise(wled: FakeWled) -> None:
    """The sunrise goes on with its share of it, without a jump, up to the new end."""
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=5, start_progress=0.85, fps=50))
    task = draw.start()
    await asyncio.sleep(0.3)
    before = len(wled.lit)
    draw.player.limit(HALF)
    await asyncio.sleep(0.3)
    lower = wled.lit[before - 1 :]
    assert max(lower[-1]) <= HALF < max(lower[0])
    for a, b in itertools.pairwise(lower):
        assert max(abs(x - y) for x, y in zip(a, b, strict=True)) < 40
    await task
    await asyncio.sleep(0.05)
    assert draw.ended == [Outcome.COMPLETED] and wled.lit[-1] == bytes([HALF] * 32)


async def test_new_maximum_at_the_very_end_of_a_sunrise(wled: FakeWled) -> None:
    """The sunrise isn't over before it's there."""
    draw = Draw(wled)

    def progress(p: float) -> None:
        if p == 1.0:
            draw.player.limit(HALF)

    draw.player = Player(wled.client(), wled.strip, on_progress=progress)
    await draw.play(duration_s=0.2)
    assert bytes([255] * 32) in wled.lit and wled.lit[-1] == bytes([HALF] * 32)


async def test_new_maximum_after_a_sunrise(wled: FakeWled) -> None:
    """The color that WLED holds follows, down and up."""
    wled.become(plain(255, 255, 255, 255))
    for before, maximum in ((255, HALF), (HALF, 255)):
        wled.lit = wled.lit[-1:]
        draw = Draw(wled, before)
        draw.player.limit(maximum)
        await draw.player.run()
        await asyncio.sleep(0.05)
        assert wled.lit[-1] == bytes([maximum] * 32)
        assert is_steady(levels(wled)) and len({*wled.lit}) > 5
        assert not wled.live and wled.state["on"] and draw.ended == []


async def test_new_maximum_while_it_goes_back(wled: FakeWled) -> None:
    """It holds for what comes back after a sunrise, too."""
    wled.become({**STATE, "on": True, "bri": 200})
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=60, start_progress=0.8))
    task = draw.start()
    await asyncio.sleep(0.3)
    draw.player.stop()
    draw.player.limit(100)
    await task
    assert wled.strip.effect and wled.state["bri"] == 100


async def test_hold_then_go_back(wled: FakeWled) -> None:
    """With a hold, the end shows for a while before the light fades back."""
    draw = Draw(wled)
    await draw.play(duration_s=0.2, hold_s=0.3)
    assert draw.ended == [Outcome.COMPLETED]
    assert bytes([255] * 32) in wled.lit and wled.lit[-1] == DARK
    assert not wled.state["on"]


async def test_sunrise_again_before_it_went_back(wled: FakeWled) -> None:
    """A sunrise started while an effect is still on its way back returns to it later."""
    wled.become({**STATE, "on": True})
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=60, start_progress=0.8))
    task = draw.start()
    await asyncio.sleep(0.3)
    draw.player.stop()
    await asyncio.sleep(0.05)
    draw.player.play(sunrise(), RunSpec(duration_s=0.1, hold_s=0.0))
    await task
    assert wled.strip.effect and wled.state["bri"] == 77


async def test_a_brightness_ends_the_sunrise(wled: FakeWled) -> None:
    """The light goes from the sunrise's color to warm white without getting dark."""
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=60, start_progress=0.8, fps=50))
    task = draw.start()
    await asyncio.sleep(0.3)
    assert not draw.player.warm and draw.player.level > 50
    lit = len(wled.lit)
    draw.player.fade(120)
    assert draw.player.warm and draw.ended == [Outcome.INTERRUPTED]
    await task
    await asyncio.sleep(0.05)
    assert wled.lit[-1] == white(120) and min(levels(wled)[lit:]) > 500


async def test_a_brightness_before_the_sun_is_up(wled: FakeWled) -> None:
    """A sunrise that's still waiting for the dark is called off."""
    wled.become(plain(0, 0, 0, 255))
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=60))
    task = draw.start()
    await asyncio.sleep(0.05)
    draw.player.fade(200)
    await task
    assert draw.ended == [Outcome.INTERRUPTED] and draw.progress == []
    assert DARK not in wled.lit and wled.lit[-1] == white(200)


@pytest.mark.parametrize("then", [None, 60])
async def test_someone_else_changes_the_light(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch, then: int | None
) -> None:
    """A change from elsewhere ends the sunrise and is kept, unless there's a new command."""
    monkeypatch.setattr(player, "POLL_S", 0.05)
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=60))
    task = draw.start()
    await asyncio.sleep(0.3)
    post = draw.player.client.post

    async def busy(body: dict[str, Any], timeout: float | None = None) -> None:
        await post(body, timeout)
        if body == {"live": False} and then is not None:
            draw.player.fade(then)

    monkeypatch.setattr(draw.player.client, "post", busy)
    wled.state.update(plain(200, 0, 0, 0))
    await task
    assert draw.ended == [Outcome.INTERRUPTED] and draw.player.live_confirmed
    assert {"live": False} in wled.posts and not wled.live
    red = wled.state["seg"][0]["col"][0][0] == 200
    assert red is (then is None)


async def test_stream_never_arrives(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If WLED never goes live, the sunrise fails and the light goes back."""
    monkeypatch.setattr(player, "POLL_S", 0.05)
    wled.info["live"] = False
    draw = Draw(wled)
    with pytest.raises(WledNotLive):
        await draw.play(duration_s=60)
    assert not draw.player.live_confirmed and draw.ended == [Outcome.ERROR]
    assert not wled.state["on"] and wled.state["lor"] == 0


async def test_device_goes_away(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Polls that keep failing end the sunrise."""
    monkeypatch.setattr(player, "POLL_S", 0.01)
    monkeypatch.setattr(player, "MAX_POLL_MISSES", 3)
    draw = Draw(wled)
    draw.player.play(sunrise(), RunSpec(duration_s=60))
    task = draw.start()
    await asyncio.sleep(0.2)
    await wled.server.close()
    with pytest.raises(WledError):
        await task
    assert draw.ended == [Outcome.ERROR]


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
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        assert wled.lit[-1] == goal and not wled.live and wled.state["lor"] == 0


async def test_a_lost_answer_is_tried_again(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While WLED doesn't take the light back, the stream goes on."""
    draw = Draw(wled)
    post, misses = draw.player.client.post, [1, 1]

    async def flaky(body: dict[str, Any], timeout: float | None = None) -> None:
        if body == {"lor": 1} and misses:
            misses.pop()
            raise WledError
        await post(body, timeout)

    monkeypatch.setattr(draw.player.client, "post", flaky)
    await draw.fade(120)
    assert not misses and wled.lit[-1] == white(120) and is_steady(levels(wled))


async def test_gives_up_when_the_answers_stay_away(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Too many lost answers end in an error."""
    draw = Draw(wled)
    post = draw.player.client.post

    async def dead(body: dict[str, Any], timeout: float | None = None) -> None:
        if body == {"lor": 1}:
            raise WledError
        await post(body, timeout)

    monkeypatch.setattr(draw.player.client, "post", dead)
    with pytest.raises(WledError):
        await draw.fade(120)


async def test_leaving_live_mode_may_fail(
    wled: FakeWled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WLED times out of live mode by itself, and has the right color already."""
    draw = Draw(wled)
    post = draw.player.client.post

    async def flaky(body: dict[str, Any], timeout: float | None = None) -> None:
        if body == {"lor": 0, "live": False}:
            raise WledError
        await post(body, timeout)

    monkeypatch.setattr(draw.player.client, "post", flaky)
    await draw.fade(120)
    assert wled.live and wled.lit[-1] == white(120)
    assert wled.state["on"] and wled.strip.picture == white(120)


async def test_nothing_to_do(wled: FakeWled) -> None:
    """A player nobody asked for anything leaves WLED alone."""
    await Draw(wled).player.run()
    assert wled.posts == [] and wled.packets == []
