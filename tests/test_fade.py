"""Tests for the pictures of a fade."""

import itertools
import random

import pytest

from custom_components.wled_bedroom_cove_light.dimmer import warm
from custom_components.wled_bedroom_cove_light.fade import SWEEP_S, Fade, Glide
from custom_components.wled_bedroom_cove_light.picture import (
    DEFAULT_LUX,
    Segment,
    level_of,
)
from custom_components.wled_bedroom_cove_light.sunrise import Params, Renderer

SEGMENTS = [Segment(0, 41), Segment(41, 41)]
TICK = 0.02


def white(level: float) -> bytes:
    """Warm white."""
    return warm(SEGMENTS, level, 4 * 82)


def fade(picture: bytes, maximum: int = 255) -> Fade:
    """A fade that starts from a picture."""
    return Fade(SEGMENTS, picture, DEFAULT_LUX, maximum)


def sunrise(progress: float) -> bytes:
    """A sunrise up to 80 % of a maximum of 204."""
    return Renderer(Params(peak=0.8), SEGMENTS).frame(progress, 204)


def light(picture: bytes) -> float:
    """How bright a picture is."""
    return level_of(picture, SEGMENTS, DEFAULT_LUX)


def film(
    fade: Fade, *asks: tuple[float, float], seconds: float = 3.0
) -> list[list[int]]:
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


def steps(pictures: list[list[int]]) -> list[int]:
    """How many pixels change from one tick to the next."""
    return [
        sum(a != b for a, b in zip(before, after, strict=True))
        for before, after in itertools.pairwise(pictures)
    ]


def halves(picture: list[int]) -> list[list[int]]:
    """Each half of each strip, from the middle to the end."""
    return [
        half
        for s in (0, 41)
        for half in (picture[s + 20 :: -1][:21], picture[s + 20 : s + 41])
    ]


def is_curtain(picture: list[int]) -> bool:
    """Whether every strip is the brighter the closer to its ends, but for rounding."""
    return all(b >= a - 1 for h in halves(picture) for a, b in itertools.pairwise(h))


def arrivals(pictures: list[list[int]], value: float) -> list[int]:
    """When each pixel of the first half of a strip crosses a value, from the middle to the end."""
    start = pictures[0][0]
    return [
        next(t for t, p in enumerate(pictures) if (p[i] > value) != (start > value))
        for i in range(20, -1, -1)
    ]


@pytest.mark.parametrize(
    ("start", "goal"), [(0, 139), (0, 3), (3, 5), (20, 60), (45, 50), (60, 204)]
)
def test_more_light_comes_in_from_the_ends(start: int, goal: int) -> None:
    """Any increase reaches the ends of each segment first and its middle last."""
    pictures = film(fade(white(start)), (0, goal))
    assert pictures[0] == [start] * 82 and pictures[-1] == [goal] * 82
    assert all(is_curtain(p) for p in pictures)
    when = arrivals(pictures, (start + goal) / 2)
    assert when[0] - when[-1] == pytest.approx(SWEEP_S / TICK, abs=5)
    for before, after in itertools.pairwise(pictures):
        assert all(a <= b for a, b in zip(before, after, strict=True))


@pytest.mark.parametrize(
    ("start", "goal"), [(139, 0), (3, 0), (5, 3), (60, 20), (50, 45), (204, 60)]
)
def test_less_light_opens_from_the_middle(start: int, goal: int) -> None:
    """Any decrease reaches the middle of each segment first and its ends last."""
    pictures = film(fade(white(start)), (0, goal))
    assert pictures[0] == [start] * 82 and pictures[-1] == [goal] * 82
    assert all(is_curtain(p) for p in pictures)
    when = arrivals(pictures, (start + goal) / 2)
    assert when[-1] - when[0] == pytest.approx(SWEEP_S / TICK, abs=5)
    for before, after in itertools.pairwise(pictures):
        assert all(a >= b for a, b in zip(before, after, strict=True))


def test_it_starts_at_once() -> None:
    """Whatever the change, something moves within about a tenth of a second, and nothing after two."""
    levels = (0, 0.25, 0.5, 1, 1.5, 3, 20, 204)
    for start, goal in itertools.permutations(levels, 2):
        pictures = film(fade(white(start)), (0, goal))
        assert any(steps(pictures)[:6]), (start, goal)
        assert not any(steps(pictures)[102:]), (start, goal)


def lit(picture: list[int]) -> tuple[list[int], list[int]]:
    """How far from the middle each strip is lit, 0..20 (or -20 on the other side)."""
    first, last = (
        [i - 20 for i, v in enumerate(picture[s : s + 41]) if v] for s in (0, 41)
    )
    return first, last


@pytest.mark.parametrize(
    ("start", "goal"),
    [
        (0, 0.25),
        (0, 0.5),
        (0, 1),
        (0.25, 0.5),
        (0.5, 1),
        (1, 0.5),
        (0.5, 0.25),
        (0.25, 0),
        (0.5, 0),
        (1, 0),
    ],
)
def test_dimmest_steps_open_and_close_from_the_ends(start: float, goal: float) -> None:
    """Like curtains: the middle is dark first and lit last, and one strip follows the other."""
    pictures = film(fade(white(start)), (0, goal))
    assert pictures[0] == list(white(start)[3::4])
    assert pictures[-1] == list(white(goal)[3::4])
    for picture in pictures:
        for strip in lit(picture):
            dark = 41 - len(strip)
            assert [*map(abs, strip)] == [
                abs(i) for i in range(-20, 21) if abs(i) > (dark - 1) / 2
            ]
        assert len(lit(picture)[0]) <= len(lit(picture)[1])
    assert max(steps(pictures)) <= 8


def test_the_lowest_step_ends_gently() -> None:
    """On a long strip, the last pixels light up one at a time at each end."""
    long = [Segment(0, 131), Segment(131, 131)]
    change = Fade(long, bytes(4 * 262), DEFAULT_LUX)
    change.aim(0.25, 0.0)
    pictures = [list(change.frame(tick * TICK)[3::4]) for tick in range(80)]
    changed = [n for n in steps(pictures) if n]
    assert sum(changed) == 66 and max(changed) <= 6 and changed[-6:] == [2] * 6


@pytest.mark.parametrize(
    "goals", [(0.25, 0.5, 1, 1.5, 2.5), (1.5, 1, 0.5, 0.25, 0), (0.5, 0, 0.25, 0, 1)]
)
@pytest.mark.parametrize("start", [0, 0.25, 0.5, 2.5])
@pytest.mark.parametrize("ticks", [3, 5, 11, 40, 75])
def test_knob_turned_through_the_dimmest_steps(
    start: float, goals: tuple[float, ...], ticks: int
) -> None:
    """No command changes the picture by itself, however quickly the next one comes."""
    change, now = fade(white(start)), 0.0
    for goal in goals:
        picture = change.frame(now)
        change.aim(goal, now)
        assert change.frame(now) == picture
        for _ in range(ticks):
            now += TICK
            before, picture = picture, change.frame(now)
            assert sum(a != b for a, b in zip(before, picture, strict=True)) <= 30
    assert change.done(now + 3.0) and change.frame(now + 3.0) == white(goals[-1])


def test_a_knob_that_keeps_turning() -> None:
    """The middle follows as closely as after a single step, and never waits for the last one."""
    clicks = [(0.1 * i, 5 * 1.2 ** (i + 1)) for i in range(20)]
    pictures = film(fade(white(5)), *clicks, seconds=4.0)
    assert all(is_curtain(p) for p in pictures)
    ends, middle = ([p[i] for p in pictures] for i in (0, 20))
    late = int(SWEEP_S / TICK)
    for t in range(late, 100):
        assert middle[t] == pytest.approx(ends[t - late], abs=1)
    assert middle[60] > 10


@pytest.mark.parametrize("goal", [0.25, 0.5, 1, 3])
def test_on_just_when_it_got_dark(goal: float) -> None:
    """It comes in as ever, even if the fade to off isn't over yet."""
    first = film(fade(bytes(4 * 82)), (0, goal))[8]
    change = fade(white(1))
    change.aim(0, 0.0)
    dark = next(t for t in range(100) if not any(change.frame(t * TICK)))
    for wait in range(dark, dark + 6):
        change = fade(white(1))
        change.aim(0, 0.0)
        assert not any(change.frame(wait * TICK))
        change.aim(goal, wait * TICK)
        assert list(change.frame((wait + 8) * TICK)[3::4]) == first


@pytest.mark.parametrize(("start", "goal"), [(2, 204), (204, 2), (0, 204), (204, 0)])
def test_brightness_glides_evenly(start: int, goal: int) -> None:
    """The light changes in steps too small to see, and only one way."""
    pictures = film(fade(white(start)), (0, goal))
    seen = [(sum(p) / 82 / 255) ** (1 / 2.2) for p in pictures]
    assert max(abs(b - a) for a, b in itertools.pairwise(seen)) < 0.05
    assert seen in (sorted(seen), sorted(seen, reverse=True))


def test_turning_around_keeps_what_shows() -> None:
    """Off in the middle of on, and on again, start from the picture at that moment."""
    pictures = film(fade(bytes(4 * 82)), (0, 139), (0.4, 0), (0.8, 139))
    assert pictures[-1] == [139] * 82 and all(is_curtain(p) for p in pictures)
    largest = max(
        abs(a - b)
        for before, after in itertools.pairwise(pictures)
        for a, b in zip(before, after, strict=True)
    )
    assert largest < 20  # the edge takes its time to pass a pixel


def test_no_pixel_stands_out_however_often_it_turns_around() -> None:
    """Neighbours stay as close as the rounding of the dimmest levels allows."""
    rng = random.Random(2)
    for _ in range(40):
        asks, now = [], 0.0
        for _ in range(6):
            asks.append((now, rng.choice([0, 0.25, 1, 5, 20, 139, 204])))
            now += rng.uniform(0.05, 0.9)
        pictures = film(fade(white(rng.choice([0, 1, 60]))), *asks, seconds=now + 2)
        assert all(is_curtain(p) for p in pictures)


@pytest.mark.parametrize("progress", [0.5, 0.8, 0.9])
def test_white_takes_over_from_a_sunrise(progress: float) -> None:
    """Warm white as bright as the sunrise replaces it without much of a change in light."""
    picture = sunrise(progress)
    level = light(picture)
    change = fade(picture, 204)
    assert not change.warm and change.goal == level and change.done(0.0)
    assert change.frame(0.0) == picture
    change.aim(round(level), 0.0)
    levels = [light(change.frame(t * TICK)) for t in range(150)]
    assert change.warm and not change.done(0.6)
    assert min(levels) > 0.95 * level - 0.5 and max(levels) < 1.05 * level + 0.5
    assert change.frame(3.0) == white(round(level))


@pytest.mark.parametrize(("goal", "first"), [(204, 0), (100, 0), (40, 20), (3, 20)])
def test_white_comes_from_the_ends_only_if_its_brighter(goal: int, first: int) -> None:
    """The colors of a sunrise give way in the same direction as the brightness changes."""
    change = fade(sunrise(0.8), 204)
    assert 40 < change.goal < 100
    change.aim(goal, 0.0)
    colors = [
        next(t for t in range(100) if not any(change.frame(t * TICK)[4 * i :][:3]))
        for i in (0, 20)
    ]
    early = 0 if first == 0 else 1
    assert colors[early] < 0.5 / TICK < colors[1 - early]


def test_off_takes_the_colors_along() -> None:
    """A sunrise that's switched off keeps its colors while it opens from the middle."""
    picture = sunrise(0.8)
    change = fade(picture, 204)
    change.aim(0, 0.0)
    halfway = change.frame(0.5)
    assert not any(halfway[4 * 20 :][:4]) and halfway[0] > 0.5 * picture[0]
    assert not any(change.frame(3.0))
    change.aim(100, 0.5)  # and white comes back in from the ends
    later = change.frame(0.9)
    assert not any(later[:3]) and later[3] > 20 and not any(later[4 * 20 :][:4])
    assert change.frame(4.0) == white(100)
    red = fade(bytes((180, 0, 0, 0)) * 82)
    red.aim(0, 0.0)
    assert not any(any(red.frame(t * TICK)[3::4]) for t in range(150))
    red.aim(100, 3.0)  # and nothing of a color that's gone
    assert not any(any(red.frame(3.0 + t * TICK)[::4]) for t in range(150))


def test_a_brighter_sunrise_dims_to_the_maximum() -> None:
    """The end of a sunrise is brighter than warm white can be."""
    end = fade(bytes([204] * 4) * 82)
    assert end.goal > 500
    end.aim(204, 0.0)
    levels = [light(end.frame(t * TICK)) for t in range(150)]
    assert levels == sorted(levels, reverse=True) and levels[-1] == pytest.approx(204)


@pytest.mark.parametrize("goal", [204, 102, 20])
@pytest.mark.parametrize(
    "picture",
    [
        *map(sunrise, (0.7, 0.8, 0.9, 1.0)),
        *(bytes(color) * 82 for color in ((0, 0, 100, 0), (204, 0, 0, 0))),
    ],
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
        lights = [light(p) for p in after]
        assert lights in (sorted(lights), sorted(lights, reverse=True))
        now += 2.0
        assert change.done(now) and after[-1] == b"".join(bytes(c) * 41 for c in colors)


def test_a_picture_above_the_maximum_comes_down_to_a_new_one() -> None:
    """Whatever it was before, no channel ends up above the maximum."""
    change = fade(bytes((255, 100, 0, 0)) * 82, 204)
    assert change.frame(0.0) == bytes((255, 100, 0, 0)) * 82
    change.limit(153, 0.0)
    assert change.frame(2.0) == bytes((153, 60, 0, 0)) * 82


@pytest.mark.parametrize(
    ("maximum", "after"), [(204, (100, 40, 0, 0)), (50, (50, 20, 0, 0))]
)
def test_a_picture_comes_back_from_the_dark(
    maximum: int, after: tuple[int, ...]
) -> None:
    """It comes in from the ends, no brighter than the maximum."""
    change = fade(bytes((100, 40, 0, 0)) * 82, maximum)
    change.rise(1.0)
    assert not change.warm and not any(change.frame(1.0))
    pictures = [change.frame(1.0 + t * TICK) for t in range(100)]
    assert pictures[-1] == bytes(after) * 82 and change.done(3.0)
    reds = [list(p[::4]) for p in pictures]
    assert all(is_curtain(p) for p in reds) and any(p[0] > p[20] for p in reds)
    assert max(max(p) for p in pictures) == after[0]


def test_white_takes_over_while_a_picture_still_follows_the_maximum() -> None:
    """The fade starts from what shows at that moment."""
    change = fade(sunrise(1.0), 204)
    change.limit(102, 0.0)
    before = change.frame(0.2)
    change.aim(100, 0.2)
    after = [change.frame(0.2 + t * TICK) for t in range(150)]
    assert max(abs(a - b) for a, b in zip(before, after[0], strict=True)) <= 1
    lights = [light(p) for p in after]
    assert lights == sorted(lights, reverse=True) and after[-1] == white(100)


def test_glide_never_overshoots() -> None:
    """However often the goal changes, the level only moves towards it, and never jumps."""
    rng = random.Random(1)
    for _ in range(300):
        glide, now = Glide(rng.choice([0.0, 3.0, 204.0])), 0.0
        for _ in range(6):
            before = glide.level(now)
            glide.aim(rng.randint(0, 255), now)
            assert glide.level(now) == pytest.approx(before, abs=1.3)
            for _ in range(rng.randint(1, 30)):
                a, now = glide.level(now), now + TICK
                b = glide.level(now)
                assert min(a, glide.goal) - 1e-6 <= b <= max(a, glide.goal) + 1e-6


def test_glide_keeps_its_speed() -> None:
    """A goal that moves on, like that of a knob, doesn't hold it up."""
    glide = Glide(20.0)
    glide.aim(100, 0.0)
    before = glide.level(0.16) - glide.level(0.14)
    glide.aim(120, 0.16)
    assert glide.level(0.18) - glide.level(0.16) > 0.8 * before > 1


@pytest.mark.parametrize("length", [1, 2, 3, 4])
def test_short_segments(length: int) -> None:
    """Where a pixel is the middle, an end, or both."""
    short = [Segment(0, length)]
    change = Fade(short, bytes(4 * length), DEFAULT_LUX)
    now = 0.0
    for goal in (100, 0.5, 1, 0.5, 0):
        change.aim(goal, now)
        now += 5.0
        assert change.done(now) and change.frame(now) == warm(short, goal, 4 * length)
