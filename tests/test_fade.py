"""Tests for the pictures of a warm white fade."""

import itertools
import random

import pytest

from custom_components.wled_bedroom_cove_light.fade import Fade, Glide
from custom_components.wled_bedroom_cove_light.picture import (
    DEFAULT_LUX,
    Segment,
    level_of,
)
from custom_components.wled_bedroom_cove_light.sunrise import Params, Renderer

SEGMENTS = [Segment(0, 41), Segment(41, 41)]
TICK = 0.02


def white(level: int) -> bytes:
    """Warm white all over."""
    return bytes((0, 0, 0, level)) * 82


def fade(picture: bytes, maximum: int = 255) -> Fade:
    """A fade that starts from a picture."""
    return Fade(SEGMENTS, picture, DEFAULT_LUX, maximum)


def sunrise(progress: float) -> bytes:
    """A sunrise up to 80 % of a maximum of 204."""
    return Renderer(Params(peak=0.8), SEGMENTS).frame(progress, 204)


def film(fade: Fade, *asks: tuple[float, int], seconds: float = 3.0) -> list[list[int]]:
    """The white of every pixel at every tick, with levels asked for on the way."""
    waiting = list(asks)
    pictures = []
    for tick in range(int(seconds / TICK)):
        now = tick * TICK
        while waiting and now >= waiting[0][0]:
            before = fade.frame(now)
            fade.aim(waiting.pop(0)[1], now)
            after = fade.frame(now)
            assert max(abs(a - b) for a, b in zip(before, after, strict=True)) <= 1
        frame = fade.frame(now)
        assert not any(frame[c::4] != bytes(82) for c in range(3))
        pictures.append(list(frame[3::4]))
    assert fade.done(seconds)
    return pictures


def test_on_spreads_from_the_middle() -> None:
    """Turning on lights the middle of each segment first, and no pixel ever dims."""
    pictures = film(fade(bytes(4 * 82)), (0, 139))
    halfway = pictures[20]
    assert min(halfway[20], halfway[61]) > 30 and halfway[0] == halfway[81] == 0
    assert pictures[0] == [0] * 82 and pictures[-1] == [139] * 82
    for before, after in itertools.pairwise(pictures):
        assert all(a <= b for a, b in zip(before, after, strict=True))


def test_off_spreads_from_the_middle_and_dims() -> None:
    """Turning off darkens the middle first, while the rest dims along."""
    pictures = film(fade(white(139)), (0, 0))
    halfway = pictures[25]
    assert halfway[20] == halfway[61] == 0 and 10 < halfway[0] < 60
    assert pictures[-1] == [0] * 82
    for before, after in itertools.pairwise(pictures):
        assert all(a >= b for a, b in zip(before, after, strict=True))


@pytest.mark.parametrize(("start", "goal"), [(2, 204), (204, 2), (3, 5)])
def test_brightness_glides_evenly(start: int, goal: int) -> None:
    """A new brightness moves the whole strip together, in steps too small to see."""
    pictures = film(fade(white(start)), (0, goal))
    assert pictures[0] == [start] * 82 and pictures[-1] == [goal] * 82
    seen = [(sum(p) / 82 / 255) ** (1 / 2.2) for p in pictures]
    assert max(abs(b - a) for a, b in itertools.pairwise(seen)) < 0.04
    assert seen in (sorted(seen), sorted(seen, reverse=True))
    assert all(max(p) - min(p) <= 1 for p in pictures)


def test_brightness_changes_while_it_still_spreads() -> None:
    """What's lit already goes to the new level, and the spreading isn't held up."""
    alone = film(fade(bytes(4 * 82)), (0, 200))
    changed = film(fade(bytes(4 * 82)), (0, 200), (0.4, 20))
    assert changed[21][20] > 60 and changed[-1] == [20] * 82
    assert changed[34][20] < changed[21][20]
    for before, after in zip(alone[:36], changed[:36], strict=True):
        assert abs(sum(map(bool, before)) - sum(map(bool, after))) <= 4
    assert 0 in changed[21] and 0 not in changed[35]


def test_turning_around_keeps_what_shows() -> None:
    """Off in the middle of on, and on again, start from the picture at that moment."""
    pictures = film(fade(bytes(4 * 82)), (0, 139), (0.4, 0), (0.8, 139))
    assert pictures[-1] == [139] * 82
    steps = [
        max(abs(a - b) for a, b in zip(before, after, strict=True))
        for before, after in itertools.pairwise(pictures)
    ]
    assert max(steps) < 45  # the edge passes a pixel within 0.16 s


def test_no_pixel_stands_out_after_turning_around() -> None:
    """The rounding of the picture it turned around at doesn't grow with the light."""
    for tick in range(10, 25):
        off, on = tick * TICK, (tick + 15) * TICK
        pictures = film(fade(bytes(4 * 82)), (0, 139), (off, 0), (on, 139))
        for picture in pictures[tick + 15 :]:
            assert all(b <= a + 1 for a, b in itertools.pairwise(picture[27:41]))


@pytest.mark.parametrize("progress", [0.5, 0.8, 0.9])
def test_white_takes_over_from_a_sunrise(progress: float) -> None:
    """Warm white as bright as the sunrise replaces it without much of a change in light."""
    picture = sunrise(progress)
    level = level_of(picture, SEGMENTS, DEFAULT_LUX)
    change = fade(picture, 204)
    assert change.on is None and change.goal == level and change.done(0.0)
    assert change.frame(0.0) == picture
    change.aim(round(level), 0.0)
    levels = [
        level_of(change.frame(t * TICK), SEGMENTS, DEFAULT_LUX) for t in range(150)
    ]
    assert min(levels) > 0.95 * level - 0.5 and max(levels) < 1.05 * level + 0.5
    assert change.frame(3.0) == white(round(level))


def test_a_brighter_sunrise_dims_to_the_maximum() -> None:
    """The end of a sunrise is brighter than warm white can be."""
    end = fade(bytes([204] * 4) * 82)
    assert end.goal > 500
    end.aim(204, 0.0)
    levels = [level_of(end.frame(t * TICK), SEGMENTS, DEFAULT_LUX) for t in range(150)]
    assert levels == sorted(levels, reverse=True) and levels[-1] == pytest.approx(204)


@pytest.mark.parametrize("goal", [204, 102, 20])
@pytest.mark.parametrize(
    "picture", [*map(sunrise, (0.7, 0.8, 0.9, 1.0)), bytes((0, 0, 100, 0)) * 82]
)
def test_no_channel_goes_above_the_maximum(picture: bytes, goal: int) -> None:
    """Keeping the brightness even on the way to warm white doesn't overdrive anything."""
    change = fade(picture, 204)
    change.aim(goal, 0.0)
    assert max(max(change.frame(t * TICK)) for t in range(150)) <= 204
    assert change.frame(3.0) == white(goal)


def test_a_picture_keeps_its_share_of_the_maximum() -> None:
    """With a new maximum its colors stay, and it glides to the new brightness."""
    picture = bytes((200, 90, 0, 1)) * 41 + bytes((0, 0, 40, 200)) * 41
    change, now = fade(picture, 200), 0.0
    for maximum, colors in (
        (80, ((80, 36, 0, 1), (0, 0, 16, 80))),  # what's lit stays lit
        (255, ((255, 115, 0, 3), (0, 0, 51, 255))),
    ):
        before = [change.frame(now)]
        change.limit(maximum, now)
        after = [change.frame(now + t * TICK) for t in range(100)]
        for a, b in itertools.pairwise(before + after):
            assert max(abs(x - y) for x, y in zip(a, b, strict=True)) <= 16
        lit = [level_of(p, SEGMENTS, DEFAULT_LUX) for p in after]
        assert lit in (sorted(lit), sorted(lit, reverse=True))
        now += 2.0
        assert change.done(now) and after[-1] == b"".join(bytes(c) * 41 for c in colors)


def test_a_picture_above_the_maximum_comes_down_to_a_new_one() -> None:
    """Whatever it was before, no channel ends up above the maximum."""
    change = fade(bytes((255, 100, 0, 0)) * 82, 204)
    assert change.frame(0.0) == bytes((255, 100, 0, 0)) * 82
    change.limit(153, 0.0)
    assert change.frame(2.0) == bytes((153, 60, 0, 0)) * 82


def test_white_takes_over_while_a_picture_still_follows_the_maximum() -> None:
    """The fade starts from what shows at that moment."""
    change = fade(sunrise(1.0), 204)
    change.limit(102, 0.0)
    before = change.frame(0.2)
    change.aim(100, 0.2)
    after = [change.frame(0.2 + t * TICK) for t in range(150)]
    assert max(abs(a - b) for a, b in zip(before, after[0], strict=True)) <= 1
    lit = [level_of(p, SEGMENTS, DEFAULT_LUX) for p in after]
    assert lit == sorted(lit, reverse=True) and after[-1] == white(100)


def test_glide_never_overshoots() -> None:
    """However often the goal changes, the level only moves towards it, and never jumps."""
    rng = random.Random(1)
    for _ in range(300):
        glide, now = Glide(rng.choice([0.0, 3.0, 204.0])), 0.0
        for _ in range(6):
            before = glide.level(now)
            glide.aim(rng.randint(0, 255), now, rng.uniform(0.3, 1.5))
            assert glide.level(now) == pytest.approx(before, abs=1.3)
            for _ in range(rng.randint(1, 30)):
                a, now = glide.level(now), now + TICK
                b = glide.level(now)
                assert min(a, glide.goal) - 1e-6 <= b <= max(a, glide.goal) + 1e-6


def test_single_pixel_segments() -> None:
    """A segment of one pixel is all middle."""
    one = Fade([Segment(0, 1)], bytes(4), DEFAULT_LUX)
    one.aim(100, 0.0)
    assert one.frame(5.0) == bytes((0, 0, 0, 100))
