"""Tests for the WLED client and device checks."""

import asyncio
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest

from custom_components.wled_bedroom_cove_light.picture import DEFAULT_LUX
from custom_components.wled_bedroom_cove_light.wled import (
    Problem,
    Strip,
    WledClient,
    WledError,
    check_device,
    color_input_for,
    gamma_table,
    probe,
)

from .conftest import GAMMA, INFO, LEVELS, FakeWled, holding


async def test_large_frames_split(wled: FakeWled) -> None:
    """A frame over one packet's worth goes out as several, pushed on the last."""
    client = wled.client()
    with pytest.raises(WledError, match="isn't open"):
        client.send_frame(b"")
    await client.open_stream()
    client.send_frame(bytes(4 * 500))
    client.send_frame(bytes(4))
    client.close()
    async with asyncio.timeout(2):
        while len(wled.packets) < 3:
            await asyncio.sleep(0.01)
    assert [p[0] for p in wled.packets] == [0x40, 0x41, 0x41]
    assert [p[1] for p in wled.packets] == [1, 1, 2]
    assert [int.from_bytes(p[4:8]) for p in wled.packets] == [0, 1440, 0]
    assert [len(p) - 10 for p in wled.packets] == [1440, 560, 4]


async def test_probe(wled: FakeWled) -> None:
    """The probe reads info and cfg, and assumes defaults when a PIN hides cfg."""
    wled.cfg = {"if": {"live": {"mso": True}}}
    assert await probe(wled.client()) == (INFO, wled.cfg, {Problem.MAIN_SEGMENT_ONLY})
    wled.cfg = None
    assert await probe(wled.client()) == (INFO, {}, set())


async def test_unreachable(socket_enabled: None) -> None:
    """Connection failures are WledError."""
    async with aiohttp.ClientSession() as session:
        with pytest.raises(WledError):
            await WledClient(session, "127.0.0.1", http_port=9, timeout=0.5).info()
        no_route = patch.object(
            asyncio.get_running_loop(), "create_datagram_endpoint", side_effect=OSError
        )
        with no_route, pytest.raises(WledError):
            await WledClient(session, "127.0.0.1").open_stream()


def test_gamma() -> None:
    """Color gamma is found from cfg and inverted for the handoff color."""
    assert gamma_table({"light": {"gc": {"col": 1.0, "val": 2.2}}}) is None
    t = gamma_table({"light": {"gc": {"col": 2.2, "val": 2.2}}})
    assert t is not None
    assert t[0] == 0 and t[255] == 255 and t[128] == 56
    assert color_input_for(255, t) == 255 and t[color_input_for(56, t)] == 56
    assert color_input_for(100, None) == 100


@pytest.mark.parametrize("level", LEVELS)
def test_a_state_tells_its_level(level: float) -> None:
    """What was left on the light is found again, after a restart for example."""
    strip = Strip(holding(level), GAMMA)
    assert strip.levels == LEVELS and strip.level(DEFAULT_LUX) == level
    assert not strip.effect and strip.plain
    assert strip.colors(strip.picture) == strip.white(level)


@pytest.mark.parametrize(
    "change",
    [
        {"fx": 84},
        {"sx": 1},
        {"ix": 0},
        {"pal": 5},
        {"grp": 2},
        {"spc": 1},
        {"of": 1},
        {"frz": True},
        {"col": [[0, 0, 0, 20], [9, 0, 0, 0], [0, 0, 0, 0]]},
    ],
)
def test_other_patterns_are_effects(change: dict[str, Any]) -> None:
    """Only a strip that's lit as this integration leaves it is one of its own steps."""
    state = holding(0.25)
    assert not Strip(state, GAMMA).effect
    state["seg"][1].update(change)
    assert Strip(state, GAMMA).effect and Strip(state, GAMMA).level(DEFAULT_LUX) == 255


@pytest.mark.parametrize(
    ("length", "halved"), [(1, False), (2, False), (3, True), (512, True), (513, False)]
)
def test_not_every_strip_can_be_half_lit(length: int, halved: bool) -> None:
    """It needs a middle, and WLED can't leave more than 256 pixels dark in a row."""
    state = holding(1)
    state["seg"][1]["stop"] = 4 + length
    strip = Strip(state, GAMMA)
    assert strip.levels == [v for v in LEVELS if halved or v != 0.25]
    left = strip.white(strip.levels[1])["seg"][1]
    assert (left["fx"] == 83) is halved
    if halved:
        assert max(left["sx"], left["ix"]) < 256
        assert 2 * (left["sx"] + 1) + left["ix"] + 1 == length


@pytest.mark.parametrize("ends", [0, 9])
def test_pictures_with_more_colors(ends: int) -> None:
    """A segment gets the color of its first pixel, which is all that WLED can do."""
    picture = bytes((ends, 0, 0, 0, 20, 5, 0, 0, 20, 5, 0, 0, ends, 0, 0, 0)) * 2
    colors = Strip(holding(1), GAMMA).colors(picture)
    assert [s["fx"] for s in colors["seg"]] == [0, 0]
    [shown] = {tuple(s["col"][0]) for s in colors["seg"]}
    assert bool(shown[0]) is bool(ends) and not any(shown[1:])


def test_check_device() -> None:
    """Each setting that stops or distorts the sunrise is reported."""
    assert check_device(INFO, {}) == set()
    assert check_device({"leds": {"lc": 1, "rgbw": False}}, {}) == {Problem.NO_WHITE}
    cfg = {
        "if": {"live": {"en": False, "no-gc": False, "mso": True}},
        "hw": {"led": {"rgbwm": 255, "ins": [{"rgbwm": 1}]}},
    }
    assert check_device(INFO, cfg) == set(Problem) - {Problem.NO_WHITE}
