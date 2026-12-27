"""Tests for the WLED client and device checks."""

import asyncio
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest

from custom_components.wled_bedroom_cove_light.picture import DEFAULT_LUX
from custom_components.wled_bedroom_cove_light.wled import (
    NO_GAMMA,
    Problem,
    Strip,
    WledClient,
    WledError,
    check_device,
    color_input_for,
    gamma_tables,
    probe,
    udp_port,
)

from .conftest import GAMMA, INFO, LEVELS, STATE, FakeWled, holding, plain


async def test_stream(wled: FakeWled) -> None:
    """A frame over one packet's worth goes out as several, and the end twice."""
    client = wled.client()
    with pytest.raises(WledError, match="isn't open"):
        client.send_frame(b"")
    await client.open_stream()
    data = bytes(i % 251 for i in range(4 * 1000))
    client.send_frame(data)
    client.send_frame(data[:4])
    client.end_stream()
    client.close()
    async with asyncio.timeout(2):
        while len(wled.packets) < 6:
            await asyncio.sleep(0.01)
    later = [bytes((5, 10)) + i.to_bytes(2) for i in (364, 728)]
    assert wled.packets == [
        bytes((3, 10)) + data[:1456],
        later[0] + data[1456:2912],
        later[1] + data[2912:],
        bytes((3, 10)) + data[:4],
        bytes((3, 0)),
        bytes((3, 0)),
    ]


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
    assert gamma_tables({"light": {"gc": {"col": 1.0, "val": 2.2}}}) == NO_GAMMA
    t, _ = gamma_tables({"light": {"gc": {"col": 2.2, "val": 2.2}}})
    assert t[0] == 0 and t[255] == 255 and t[128] == 56
    assert color_input_for(255, t) == 255 and t[color_input_for(56, t)] == 56
    assert color_input_for(100, NO_GAMMA[0]) == 100


def test_udp_port() -> None:
    """It can be changed in WLED's settings."""
    assert udp_port({}) == 21324
    assert udp_port({"if": {"sync": {"port0": 21000}}}) == 21000


@pytest.mark.parametrize(
    ("color", "segment", "light", "leds"),
    [
        ((0, 0, 0, 255), 255, 139, (0, 0, 0, 139)),
        ((0, 0, 0, 255), 255, 1, (0, 0, 0, 1)),
        ((0, 0, 0, 255), 128, 255, (0, 0, 0, 127)),
        ((0, 0, 0, 255), 40, 255, (0, 0, 0, 39)),
        ((0, 0, 0, 200), 200, 77, (0, 0, 0, 35)),
        ((255, 180, 0, 0), 255, 255, (255, 119, 0, 0)),
        ((255, 180, 0, 0), 255, 100, (101, 47, 0, 0)),
        ((200, 90, 0, 5), 255, 100, (59, 10, 0, 0)),
        ((200, 90, 30, 20), 90, 60, (13, 2, 0, 0)),
        ((9, 8, 7, 6), 255, 255, (0, 0, 0, 0)),
        ((9, 60, 7, 60), 255, 30, (0, 1, 0, 1)),
        ((255, 255, 255, 255), 255, 13, (13, 13, 13, 13)),
        ((120, 40, 200, 90), 13, 200, (2, 0, 5, 1)),
    ],
)
def test_picture(
    color: tuple[int, ...], segment: int, light: int, leds: tuple[int, ...]
) -> None:
    """It's what WLED 16.0.1's own code puts on the LEDs, with these brightnesses."""
    state = plain(*color, bri=light)
    for seg in state["seg"]:
        seg["bri"] = segment
    assert Strip(state, GAMMA).picture == bytes(leds) * 8


@pytest.mark.parametrize(
    ("state", "ready"),
    [
        (plain(0, 0, 0, 20), True),
        (plain(0, 0, 0, 20, bri=254), False),
        (plain(0, 0, 0, 20, on=False), False),
        ({**plain(0, 0, 0, 20), "lor": 1}, False),
        ({**plain(0, 0, 0, 20), "nl": {"on": True}}, False),
        ({**STATE, "on": True, "bri": 255}, False),
    ],
)
def test_ready(state: dict[str, Any], ready: bool) -> None:
    """A stream shows as it is unless WLED dims it, ignores it, or is up to something."""
    assert Strip(state, GAMMA).ready is ready


@pytest.mark.parametrize("level", LEVELS)
def test_a_state_tells_its_level(level: float) -> None:
    """What was left on the light is found again, after a restart for example."""
    strip = Strip(holding(level), GAMMA)
    assert strip.levels == LEVELS and strip.level(DEFAULT_LUX) == level
    assert not strip.effect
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
    segments = Strip(holding(1), GAMMA).colors(picture)["seg"][:2]
    assert [s["fx"] for s in segments] == [0, 0]
    [shown] = {tuple(s["col"][0]) for s in segments}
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
