"""Warm white pictures, on the way from what a strip shows to the brightness asked for."""

import copy
import math

from .dimmer import pixels, warm_level
from .picture import Rgbw, Segment, level_of

EYE = 2.2  # light = what the eye sees ** EYE
SWEEP_S = 0.5  # from the ends of a segment to its middle, or back
STEP_S = 0.35  # the shortest change of brightness of a pixel
SPAN_S = 0.35  # and what one from dark to full takes on top
SETTLED = 4.74  # rate * seconds after which a glide is 95 % there
SAMPLES = 32  # of a sweep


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

    def aim(self, goal: float, now: float) -> None:
        """Head for a goal, for as long as the change needs."""
        level = self.level(now)
        at_rest = level == self.goal
        gap, speed = (0.0, 0.0) if at_rest else self._at(now)
        self._gap = gap + _seen(self.goal) - _seen(goal)
        self._rate = SETTLED / (STEP_S + SPAN_S * abs(_seen(goal) - _seen(level)))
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


class Curtain:
    """A level that crosses a strip: more of it comes in from the ends, and less opens from the middle.

    Of what the level was during the last sweep, the ends show the most and the middle the least.
    """

    def __init__(self, level: float) -> None:
        """Rest at a level."""
        self._glides = [(-math.inf, Glide(level))]  # and since when

    @property
    def goal(self) -> float:
        """The level it leads to."""
        return self._glides[-1][1].goal

    def aim(self, goal: float, now: float, ahead: float = 0.0) -> None:
        """Head for a goal, some share of a sweep ahead."""
        since = now - ahead * SWEEP_S
        glide = copy.copy(self._glides[-1][1])
        glide.aim(goal, since)
        self._glides.append((since, glide))

    def level(self, now: float) -> float:
        """The level that has just come in."""
        return next(g for since, g in reversed(self._glides) if since <= now).level(now)

    def levels(self, now: float) -> list[float]:
        """The levels it had during the last sweep, from the least to the most."""
        ago = (SWEEP_S * i / SAMPLES for i in range(SAMPLES + 1))
        return sorted(self.level(now - t) for t in ago)

    def done(self, now: float) -> bool:
        """Whether all of the strip has the same level for good."""
        return {*self.levels(now)} == {self.goal}


def _at(way: float, levels: list[float]) -> float:
    """The level at some way from the middle, 0, to the ends, 1."""
    x = way * SAMPLES
    i = min(int(x), SAMPLES - 1)
    return levels[i] + (levels[i + 1] - levels[i]) * (x - i)


class Fade:
    """Warm white that takes the place of any picture, and changes its brightness like a curtain."""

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
        self._picture = picture
        self._replaced = math.inf  # by warm white, from this moment on
        self._inwards = True
        level = warm_level(segments, picture)
        self.warm = level is not None  # it shows or gets warm white, or nothing
        if level is None:
            level = level_of(picture, segments, weights)
        else:
            self._replaced = -math.inf
        self._level = level  # of the picture
        self._curtain = Curtain(level)

    @property
    def goal(self) -> float:
        """The level it leads to."""
        return self._curtain.goal

    def aim(self, goal: float, now: float) -> None:
        """Head for a level out of 255, 0 for off."""
        frame, ahead = self.frame(now), 0.0
        if not any(frame):
            self._replaced = -math.inf
        elif goal and self._replaced == math.inf:
            self._replaced = now
            self._inwards = goal > 0.95 * self._curtain.level(now)
        elif self.warm and self.done(now):
            ahead = self._unchanged(self.goal, goal)
        self._top = max(self._maximum, *frame)
        self._curtain.aim(goal, now, ahead)
        self.warm = True

    def limit(self, maximum: float, now: float) -> None:
        """Change the maximum; any picture but warm white keeps its share of it."""
        if not self.warm:
            self._dim(maximum / max(self._maximum, *self._picture))
            self._top = max(self._top, maximum)
            self._curtain.aim(self._level, now)
        self._maximum = maximum

    def rise(self, now: float) -> None:
        """Have the picture come in from the dark, within the maximum."""
        self._dim(min(1.0, self._maximum / max(self._picture)))
        self._curtain = Curtain(0.0)
        self._curtain.aim(self._level, now)

    def _dim(self, share: float) -> None:
        """Change the picture that it leads to."""
        self._picture = bytes(max(round(v * share), v > 0) for v in self._picture)
        self._level = level_of(self._picture, self._segments, self._weights)

    def done(self, now: float) -> bool:
        """Whether the picture is final."""
        turning = 0.0 <= now - self._replaced < SWEEP_S + STEP_S
        return self._curtain.done(now) and not turning

    def frame(self, now: float) -> bytes:
        """RGBW bytes for every pixel."""
        out = bytearray(len(self._picture))
        levels = self._curtain.levels(now)
        shares = [self._share(p.way, now) for p in self._pixels]
        light = 1.0
        if 0.0 < sum(shares) < len(shares):  # keeps the light of what's replaced
            light = self._light(shares)
        for pixel, share in zip(self._pixels, shares, strict=True):
            level = _at(pixel.way, levels)
            white = min(self._top, level * light)
            for c in range(pixel.at, pixel.at + 4):
                value = 0.0
                if share < 1.0:
                    old = min(self._top, self._picture[c] * level / self._level)
                    value = (1.0 - share) * old
                if c == pixel.at + 3:
                    value += share * white
                out[c] = pixel.drive(value)
        return bytes(out)

    def _share(self, way: float, now: float) -> float:
        """How far warm white has replaced the picture, 0..1."""
        delay = SWEEP_S * (1.0 - way if self._inwards else way)
        x = min(1.0, max(0.0, (now - self._replaced - delay) / STEP_S))
        return x * x * (3.0 - 2.0 * x)

    def _light(self, shares: list[float]) -> float:
        """How bright the picture is where it's replaced, compared to all of it."""
        lights = (
            math.sumprod(self._picture[p.at : p.at + 4], self._weights)
            for p in self._pixels
        )
        as_bright = self._weights[3] * self._level * sum(shares)
        return math.sumprod(shares, lights) / as_bright

    def _unchanged(self, level: float, goal: float) -> float:
        """For how much of a sweep to another level nothing would change yet."""
        return min(
            (
                1.0 - p.way if goal > level else p.way
                for p in self._pixels
                if p.drive(level) != p.drive(goal)
            ),
            default=0.0,
        )
