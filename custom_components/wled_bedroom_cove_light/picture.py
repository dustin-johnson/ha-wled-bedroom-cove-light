"""Pictures for a strip: RGBW bytes for every pixel, and how bright they look."""

from dataclasses import dataclass

type Rgbw = tuple[float, float, float, float]

# Pillow lux with one channel at 255 on the author's cove light; options override it per install.
DEFAULT_LUX = (78.0, 61.0, 26.0, 97.0)


@dataclass(frozen=True)
class Segment:
    """A run of pixels treated as one strip."""

    start: int
    length: int


def estimate_lux(picture: bytes, weights: Rgbw = DEFAULT_LUX) -> float:
    """Pillow lux if every pixel contributes an equal share of the measured full-strip lux."""
    n = len(picture) // 4
    return (
        sum(sum(picture[ch::4]) / 255.0 * weights[ch] / n for ch in range(4))
        if n
        else 0.0
    )


def level_of(picture: bytes, segments: list[Segment], weights: Rgbw) -> float:
    """Drive of the white LEDs alone, out of 255, that is as bright as the picture."""
    lit = (picture[4 * s.start : 4 * (s.start + s.length)] for s in segments)
    return estimate_lux(b"".join(lit), weights) / weights[3] * 255.0
