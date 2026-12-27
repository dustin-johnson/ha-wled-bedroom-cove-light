"""What a brightness means: a level of warm white, and which pixels show it when it's less than one level of them all."""

from collections.abc import Collection
from dataclasses import dataclass
import math

from .picture import Segment

DIMMEST = 3  # the brightness out of 255 that Home Assistant calls 1 %
FINE = 10  # up to this level, a strip may be a step ahead of another
GOLDEN = 0.6180339887498949  # spreads the rounding of neighbouring pixels evenly


@dataclass(frozen=True)
class Pixel:
    """A pixel, and how early it takes a step compared to the others, 0..1."""

    at: int  # offset of its color in a picture
    way: float  # from the middle of its segment, 0, to the ends, 1
    first: float  # for the step from dark
    later: float  # for all others

    def drive(self, value: float) -> int:
        """Its share, out of 255, of what all pixels show on average."""
        return min(255, int(value + (self.first if value < 1.0 else self.later)))


def pixels(segments: Collection[Segment]) -> list[Pixel]:
    """The pixels of all segments, of which the last takes every step before the others.

    The first step goes from the ends to the middle, so a light that's almost dark looks as if
    it were on its way to off. Later steps are spread evenly.
    """
    out = []
    for s, seg in enumerate(segments):
        for i in range(seg.length):
            off = abs(2 * i - seg.length + 1)  # from the middle, in half pixels
            out.append(
                Pixel(
                    at=4 * (seg.start + i),
                    way=off / max(1, seg.length - 1),
                    first=(s + (off + 0.25) / seg.length) / len(segments),
                    later=(s + (seg.start + i + 0.5) * GOLDEN % 1.0) / len(segments),
                )
            )
    return out


def _between(drive: int, strips: int) -> list[float]:
    """Levels up to the next drive level: a strip or more is there already, or half of the first one."""
    ahead = [drive + n / strips for n in range(1, strips)]
    return ahead if drive else [0.5 / strips, *ahead]


def lasting(drives: Collection[int], strips: int, *, halved: bool) -> list[float]:
    """Levels that can last, if pixels can keep these drive levels, and a strip can be half lit."""
    out = {float(d) for d in drives}
    for drive in range(FINE):
        if drive in drives and drive + 1 in drives:
            out.update(_between(drive, strips))
    if not halved:
        out.discard(0.5 / strips)
    return sorted(out)


def closest(level: float, levels: list[float]) -> float:
    """The closest of some levels."""
    return min(levels, key=lambda other: (abs(other - level), -other))


def _warm(order: list[Pixel], level: float, size: int) -> bytes:
    picture = bytearray(size)
    for pixel in order:
        picture[pixel.at + 3] = pixel.drive(level)
    return bytes(picture)


def warm(segments: Collection[Segment], level: float, size: int) -> bytes:
    """Warm white at a level, in a picture of some size in bytes."""
    return _warm(pixels(segments), level, size)


def warm_level(segments: Collection[Segment], picture: bytes) -> float | None:
    """The level of warm white in a picture, or None if it shows anything else."""
    order, white = pixels(segments), max(picture)
    for level in (float(white), *_between(white - 1, len(segments))):
        if _warm(order, level, len(picture)) == picture:
            return level
    return None


class Scale:
    """Brightness out of 255, on a curve from the dimmest level to a maximum: the dimmer, the finer."""

    def __init__(self, levels: list[float], maximum: float) -> None:
        """Reach from the first of the levels above dark to the maximum."""
        self._levels = levels
        self._dimmest = levels[1]
        self._maximum = maximum
        self._power = math.log(maximum / levels[1]) / math.log(255 / DIMMEST)

    def level(self, brightness: int) -> float:
        """The level that a brightness stands for."""
        if not brightness:
            return 0.0
        share = max(brightness, DIMMEST) / 255
        return closest(self._maximum * math.pow(share, self._power), self._levels)

    def brightness(self, level: float) -> int:
        """The brightness that a level has."""
        if not level:
            return 0
        share = max(level, self._dimmest) / self._maximum
        return min(255, round(255 * math.pow(share, 1 / self._power)))
