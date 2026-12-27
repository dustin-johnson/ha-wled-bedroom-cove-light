"""Tests for what a brightness means at the dim end, and for the pictures of it."""

import itertools

import pytest

from custom_components.wled_bedroom_cove_light.dimmer import (
    Scale,
    lasting,
    warm,
    warm_level,
)
from custom_components.wled_bedroom_cove_light.picture import (
    DEFAULT_LUX,
    Segment,
    level_of,
)
from custom_components.wled_bedroom_cove_light.wled import gamma_table

COVE = [Segment(0, 131), Segment(131, 131)]
LINEAR = {"light": {"gc": {"col": 1.0}}}
STEEP = {"light": {"gc": {"val": 2.8}}}


def levels(cfg: dict[str, object], strips: int) -> list[float]:
    """What lasts on a light with these settings."""
    return lasting(set(gamma_table(cfg) or range(256)), strips, halved=True)


def runs(picture: bytes) -> list[tuple[int, int]]:
    """The white of a picture, as how many pixels in a row have it."""
    return [(white, len([*same])) for white, same in itertools.groupby(picture[3::4])]


def test_dimmest_steps() -> None:
    """Each percent is a step of its own, down to half of one strip."""
    scale = Scale(levels({}, 2), 204)
    percent = [scale.level(round(2.55 * p)) for p in range(11)]
    assert percent == [0, 0.25, 0.5, 1, 1.5, 2.5, 3, 3.5, 4.5, 5.5, 6.5]
    knob = [scale.level(b) for b in (3, 5, 7, 10, 13, 17, 21, 26, 31, 37)]
    assert knob == [0.25, 0.5, 1, 1.5, 2.5, 3.5, 4.5, 6.5, 8.5, 11]
    assert scale.level(1) == scale.level(2) == 0.25 and scale.level(255) == 205


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        (0, [(0, 262)]),
        (0.25, [(0, 131), (1, 33), (0, 65), (1, 33)]),
        (0.5, [(0, 131), (1, 131)]),
        (1, [(1, 262)]),
        (1.5, [(1, 131), (2, 131)]),
        (204, [(204, 262)]),
    ],
)
def test_pictures_of_the_dimmest_steps(
    level: float, expected: list[tuple[int, int]]
) -> None:
    """One strip goes out first, then the middle of the other, like on the way to off."""
    picture = warm(COVE, level, 4 * 262)
    assert runs(picture) == expected
    assert not any(any(picture[c::4]) for c in range(3))
    assert level_of(picture, COVE, DEFAULT_LUX) == pytest.approx(level, rel=0.01)


@pytest.mark.parametrize("cfg", [{}, LINEAR, STEEP])
@pytest.mark.parametrize("strips", [1, 2, 3, 7])
@pytest.mark.parametrize("maximum", [26, 128, 204, 255])
def test_every_brightness(cfg: dict[str, object], strips: int, maximum: int) -> None:
    """More is never darker, and a level shows the brightness that leads to it, or close to it."""
    held = levels(cfg, strips)
    scale = Scale(held, maximum)
    shown = [scale.level(b) for b in range(256)]
    assert shown[0] == 0 < shown[1] == shown[3] == held[1] == 0.5 / strips
    assert shown == sorted(shown) and set(shown) <= set(held)
    assert abs(shown[-1] - maximum) <= 1.5
    assert scale.brightness(0) == 0 and scale.brightness(0.01) == 3
    assert scale.brightness(3 * maximum) == 255
    for level in shown:
        assert scale.level(scale.brightness(level)) == pytest.approx(level, rel=0.02)


def test_steps_are_even_to_the_eye() -> None:
    """A knob that turns the square root of the brightness changes the cube root of the light evenly."""
    scale = Scale(levels({}, 2), 204)
    clicks = [round(255 * (0.4 + n / 32) ** 2) for n in range(20)]
    seen = [scale.level(b) ** (1 / 3) for b in clicks]
    steps = [b - a for a, b in itertools.pairwise(seen)]
    assert max(steps) < 1.25 * min(steps)


@pytest.mark.parametrize("cfg", [{}, LINEAR, STEEP])
@pytest.mark.parametrize("strips", [1, 2, 3, 7])
@pytest.mark.parametrize("length", [3, 4, 5, 6, 10, 41, 131])
def test_every_level_is_found_again(
    cfg: dict[str, object], strips: int, length: int
) -> None:
    """The picture of a level that lasts tells the level, exactly."""
    segments = [Segment(5 + n * length, length) for n in range(strips)]
    size = 4 * (5 + strips * length)
    pictures = [warm(segments, level, size) for level in levels(cfg, strips)]
    assert len({*pictures}) == len(pictures)
    assert [warm_level(segments, p) for p in pictures] == levels(cfg, strips)


def test_other_pictures_have_no_level() -> None:
    """A color, the wrong strip ahead, too far ahead, or a pixel that stands out."""
    one, two = bytes((0, 0, 0, 1)), bytes((0, 0, 0, 2))
    for picture in (
        bytes((1, 0, 0, 1)) * 262,
        one * 131 + bytes(4 * 131),
        bytes(4 * 131) + two * 131,
        one * 261 + two,
        bytes(4 * 131) + one * 130 + bytes(4),
    ):
        assert warm_level(COVE, picture) is None


def test_what_lasts() -> None:
    """Steps between drive levels are only for the dim end, and only where both neighbours last."""
    assert lasting({0, 1, 2, 4, 9, 10, 11}, 2, halved=True) == [
        *(0, 0.25, 0.5, 1, 1.5, 2, 4, 9, 9.5, 10, 11)
    ]
    assert lasting({0, 1, 2}, 2, halved=False) == [0, 0.5, 1, 1.5, 2]
    assert lasting({0, 1, 2}, 1, halved=True) == [0, 0.5, 1, 2]
    assert lasting({0, 16, 30}, 2, halved=True) == [0, 16, 30]
