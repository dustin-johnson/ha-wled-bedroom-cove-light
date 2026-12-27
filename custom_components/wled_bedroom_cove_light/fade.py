"""Warm white pictures, on the way from what a strip shows to the brightness asked for."""

from collections.abc import Sequence
import math

from .dimmer import pixels, warm_level
from .picture import Rgbw, Segment, level_of

EYE = 2.2  # light = what the eye sees ** EYE
ON_S = 0.7  # warm white spreads from the middle of each segment to its ends
OFF_S = 1.4  # and so does darkness
EDGE = 0.3  # width of the spreading edge, as a share of the way
STEP_S = 0.45  # the shortest change of brightness
SPAN_S = 0.7  # and what one from dark to full takes on top
SETTLED = 4.74  # rate * seconds after which a glide is 95 % there


def _seen(level: float) -> float:
    return math.pow(level / 255.0, 1.0 / EYE)


class Glide:
    """A level on its way to a goal, even to the eye: a critically damped spring."""

    def __init__(self, level: float) -> None:
        """Rest at a level."""
        self.goal = level
        self._aimed = 0.0
        self._gap = 0.0  # to the goal when it was aimed at, and the speed then
        self._speed = 0.0
        self._rate = 1.0

    def _at(self, now: float) -> tuple[float, float]:
        t = now - self._aimed
        pull = self._speed + self._rate * self._gap
        left = math.exp(-self._rate * t)
        return (self._gap + pull * t) * left, (
            self._speed - self._rate * pull * t
        ) * left

    def aim(self, goal: float, now: float, seconds: float | None = None) -> None:
        """Head for a goal, to be nearly there in some seconds, by default as many as the change needs."""
        level = self.level(now)
        if seconds is None:
            seconds = STEP_S + SPAN_S * abs(_seen(goal) - _seen(level))
        at_rest = level == self.goal
        gap, speed = (0.0, 0.0) if at_rest else self._at(now)
        self._gap = gap + _seen(self.goal) - _seen(goal)
        self._rate = SETTLED / seconds
        low, high = sorted((0.0, -self._rate * self._gap))
        self._speed = min(max(speed, low), high)
        self._aimed = now
        self.goal = goal

    def level(self, now: float) -> float:
        """The level now, exactly the goal once the rest is too small to see."""
        seen = max(0.0, _seen(self.goal) + self._at(now)[0])
        level = 255.0 * math.pow(seen, EYE)
        near = 0.005 * max(1.0, self.goal)
        return self.goal if abs(level - self.goal) <= near else level


class Fade:
    """Warm white that spreads over any picture while its brightness glides."""

    def __init__(
        self,
        segments: list[Segment],
        picture: bytes,
        weights: Rgbw,
        maximum: float = 255.0,
    ) -> None:
        """Rest on a picture; `maximum` is the most any channel gets on the way to another."""
        self._segments = segments
        self._pixels = pixels(segments)
        self._weights = weights
        self._maximum = maximum
        self._top = max(maximum, *picture)  # it may start from more
        self._picture: Sequence[float] = picture
        self._light = [1.0] * len(self._pixels)  # of each pixel it starts from
        self.on: bool | None = None  # neither warm white nor dark
        if (level := warm_level(segments, picture)) is None:
            level = level_of(picture, segments, weights)
        else:
            self.on = level > 0
        self._level = level
        self._glide = Glide(self._level)
        self._turned = -math.inf

    @property
    def goal(self) -> float:
        """The level it leads to."""
        return self._glide.goal

    def aim(self, goal: float, now: float) -> None:
        """Head for a level out of 255, 0 for off."""
        on, level, drawn = goal > 0, self._glide.level(now), self._drawn(now)
        seconds = None if on else OFF_S
        if on is not self.on:
            if dark := on and not any(self.frame(now)):
                level = min(goal, 1.0)
                seconds, self._glide = ON_S, Glide(level)
            self._light = [1.0] * len(self._pixels)
            if on and self.on is None:
                as_bright = self._weights[3] * level
                self._light = [
                    math.sumprod(drawn[p.at : p.at + 4], self._weights) / as_bright
                    for p in self._pixels
                ]
            self._picture, self._level = drawn, level
            ahead = self._unchanged(level, goal) / (1.0 + EDGE)
            self.on, self._turned = on, now - ahead * (ON_S if on else OFF_S)
            if dark and ahead:  # the middle stays dark, so light comes in from the ends
                self._glide, self._turned = Glide(0.0), -math.inf
        self._top = max(self._maximum, *drawn)
        self._glide.aim(goal, now, seconds)

    def limit(self, maximum: float, now: float) -> None:
        """Change the maximum; any picture but warm white keeps its share of it."""
        if self.on is None:
            share = maximum / max(self._maximum, *self._picture)
            picture = bytes(max(round(v * share), v > 0) for v in self._picture)
            self._picture = picture
            self._level = level_of(picture, self._segments, self._weights)
            self._top = max(self._top, maximum)
            self._glide.aim(self._level, now)
        self._maximum = maximum

    def done(self, now: float) -> bool:
        """Whether the picture is final."""
        return now - self._turned >= (ON_S if self.on else OFF_S) and (
            self.on is False or self._glide.level(now) == self._glide.goal
        )

    def frame(self, now: float) -> bytes:
        """RGBW bytes for every pixel."""
        drawn = self._drawn(now)
        out = bytearray(len(drawn))
        for pixel in self._pixels:
            for c in range(pixel.at, pixel.at + 4):
                out[c] = pixel.drive(drawn[c])
        return bytes(out)

    def _unchanged(self, *levels: float) -> float:
        """How far from the middle all pixels already look as at these levels, as a share of the way."""
        changing = (
            p.way
            for p in self._pixels
            for level in levels
            if [p.drive(v) for v in self._picture[p.at : p.at + 4]]
            != [0, 0, 0, p.drive(level)]
        )
        return min(changing, default=0.0)

    def _drawn(self, now: float) -> list[float]:
        level, shares = self._glide.level(now), self._shares(now)
        keep = level / self._level if self._level else 0.0
        white = 0.0
        if self.on:
            covered = math.sumprod(shares, self._light) / (sum(shares) or 1.0)
            white = min(self._top, level * covered)
        drawn = [0.0] * len(self._picture)
        for pixel, share in zip(self._pixels, shares, strict=True):
            for c in range(pixel.at, pixel.at + 4):
                drawn[c] = min(self._top, self._picture[c] * keep) * (1.0 - share)
            drawn[pixel.at + 3] += share * (
                white if white >= 1.0 else pixel.drive(white)
            )
        return drawn

    def _shares(self, now: float) -> list[float]:
        """How far the new picture has replaced the old one at each pixel, 0..1."""
        if self.on is None:
            return [0.0] * len(self._pixels)
        way = (now - self._turned) / (ON_S if self.on else OFF_S)
        front = (1.0 + EDGE) * min(1.0, way)
        shares = (min(1.0, max(0.0, (front - p.way) / EDGE)) for p in self._pixels)
        return [s * s * (3.0 - 2.0 * s) for s in shares]
