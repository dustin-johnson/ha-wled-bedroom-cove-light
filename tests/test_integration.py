"""Tests for the integration: flows, entities, actions, repairs and diagnostics."""

import asyncio
from collections.abc import Iterator
import copy
from datetime import timedelta
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.wled_bedroom_cove_light.const import DEFAULT_CALIBRATION, DOMAIN
from custom_components.wled_bedroom_cove_light.dimmer import Scale, closest
from custom_components.wled_bedroom_cove_light.picture import DEFAULT_LUX, Segment
from custom_components.wled_bedroom_cove_light.player import Outcome, RunSpec
from custom_components.wled_bedroom_cove_light.sunrise import Params
from custom_components.wled_bedroom_cove_light.wled import (
    Problem,
    Strip,
    WledClient,
    WledError,
    WledNotLive,
)
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import LEVELS, STATE, holding, plain

INFO = {
    "name": "Bedroom",
    "mac": "aabbccddeeff",
    "ip": "192.0.2.7",
    "leds": {"lc": 3, "rgbw": True},
}
UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
HOST = "192.0.2.7"
CALIBRATION = {"lux_red": 1, "lux_green": 2, "lux_blue": 3, "lux_white": 4}
LIGHT = "light.bedroom_light"
SWITCH = "switch.bedroom_light_sunrise"
PROGRESS = "sensor.bedroom_light_sunrise_progress"
OUTCOME = "sensor.bedroom_light_last_sunrise"
PREVIEW = "button.bedroom_light_sunrise_preview"
MAXIMUM = "number.bedroom_light_maximum_brightness"
USUAL = "number.bedroom_light_turn_on_brightness"
DURATION = "number.bedroom_light_sunrise_duration"
PEAK = "number.bedroom_light_sunrise_peak_brightness"
ENTITIES = {  # entity_id: unique_id key, name, initial state
    LIGHT: ("light", "Bedroom Light", "off"),
    SWITCH: ("sunrise", "Bedroom Light Sunrise", "off"),
    PREVIEW: ("sunrise_preview", "Bedroom Light Sunrise preview", "unknown"),
    MAXIMUM: ("maximum_brightness", "Bedroom Light Maximum brightness", "100.0"),
    USUAL: ("turn_on_brightness", "Bedroom Light Turn-on brightness", "100.0"),
    DURATION: ("sunrise_duration", "Bedroom Light Sunrise duration", "900.0"),
    PEAK: ("sunrise_peak", "Bedroom Light Sunrise peak brightness", "80.0"),
    PROGRESS: ("sunrise_progress", "Bedroom Light Sunrise progress", "unknown"),
    OUTCOME: ("last_sunrise", "Bedroom Light Last sunrise", "unknown"),
}


class FakePlayer:
    """Stands in for Player; the test decides what it reaches and how it ends."""

    made: ClassVar[list[FakePlayer]] = []

    def __init__(self, client: WledClient, strip: Strip, **kw: Any) -> None:
        """Record what the coordinator handed over."""
        self.client, self.strip, self.kw = client, strip, kw
        self.usual: float = kw["usual"]
        self.looks = 0
        self.warm = not any(strip.picture[:3])
        self.level = self.goal = strip.level(DEFAULT_LUX)
        self.fades: list[float] = []
        self.limits: list[float] = []
        self.animate: Any = None
        self.spec: RunSpec | None = None
        self.ended: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        FakePlayer.made.append(self)

    @property
    def params(self) -> Params:
        """The sunrise's parameters."""
        params: Params = self.animate([Segment(0, 4)]).prm
        return params

    def fade(self, level: float) -> None:
        """Get there at once."""
        self.finish(Outcome.INTERRUPTED)
        self.fades.append(level)
        self.level = self.goal = level

    def limit(self, maximum: float) -> None:
        """Record the new maximum."""
        self.limits.append(maximum)

    def play(self, animate: Any, spec: RunSpec) -> None:
        """Wait for the test to report progress."""
        self.animate, self.spec, self.warm = animate, spec, False

    def stop(self) -> None:
        """Go back to the dark."""
        self.goal = 0.0
        self.finish(Outcome.STOPPED)

    def look(self) -> None:
        """Count how often the coordinator asks for a check."""
        self.looks += 1

    def progress(self, p: float, level: float) -> None:
        """Report progress, as Player does."""
        self.level = self.goal = level
        self.kw["on_progress"](p)

    def finish(self, outcome: Outcome) -> None:
        """End the sunrise, as Player does."""
        if self.spec is not None:
            self.spec, self.warm = None, True
            self.kw["on_end"](outcome)

    def end(self, failure: BaseException | None = None) -> None:
        """Be done with the light, or fail."""
        if failure is None:
            self.ended.set_result(None)
        else:
            self.finish(Outcome.ERROR)
            self.ended.set_exception(failure)

    async def run(self) -> None:
        """Wait for the test."""
        await self.ended


@pytest.fixture(autouse=True)
def players() -> Iterator[list[FakePlayer]]:
    """Every player the coordinator made."""
    FakePlayer.made = []
    with patch(
        "custom_components.wled_bedroom_cove_light.coordinator.Player", FakePlayer
    ):
        yield FakePlayer.made


class FakeLight:
    """What WLED says it shows, and what it was told over HTTP."""

    def __init__(self) -> None:
        """Start switched off."""
        self.state = plain(0, 0, 0, 0, on=False)
        self.down = self.deaf = False
        self.posts: list[dict[str, Any]] = []
        self.asked = 0

    async def get(self, _: WledClient, timeout: float | None = None) -> dict[str, Any]:
        """/json/state."""
        self.asked += 1
        if self.down:
            raise WledError("down")
        return copy.deepcopy(self.state)

    async def post(
        self, _: WledClient, body: dict[str, Any], timeout: float | None = None
    ) -> None:
        """Take a state."""
        if self.deaf:
            raise WledError("deaf")
        self.posts.append(body)


@pytest.fixture(autouse=True)
def light() -> Iterator[FakeLight]:
    """The WLED light behind the address."""
    fake = FakeLight()
    with (
        patch.object(WledClient, "state", lambda *a, **kw: fake.get(*a, **kw)),
        patch.object(WledClient, "post", lambda *a, **kw: fake.post(*a, **kw)),
    ):
        yield fake


@pytest.fixture(autouse=True)
def probe() -> Iterator[AsyncMock]:
    """The device check, shared by the flow, setup, each start and diagnostics."""
    mock = AsyncMock(return_value=(INFO, {}, set()))
    with (
        patch("custom_components.wled_bedroom_cove_light.config_flow.probe", mock),
        patch("custom_components.wled_bedroom_cove_light.coordinator.probe", mock),
        patch("custom_components.wled_bedroom_cove_light.diagnostics.probe", mock),
    ):
        yield mock


def add_wled(
    hass: HomeAssistant, unique_id: str = "aabbccddeeff", host: str = HOST
) -> MockConfigEntry:
    """A light in the WLED integration, with its device."""
    wled = MockConfigEntry(
        domain="wled", unique_id=unique_id, title="Bedroom", data={"host": host}
    )
    wled.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=wled.entry_id,
        name="Bedroom",
        manufacturer="WLED",
        identifiers={("wled", unique_id)},
        connections={(dr.CONNECTION_NETWORK_MAC, format_mac(unique_id))},
    )
    return wled


def sunrise_entry(hass: HomeAssistant) -> MockConfigEntry:
    """A WLED Bedroom Cove Light entry, not yet set up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="01KSUNRISE0000000000000000",
        unique_id=UNIQUE_ID,
        title="Bedroom",
        data={},
        options={"calibration": DEFAULT_CALIBRATION},
    )
    entry.add_to_hass(hass)
    return entry


async def setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Set up WLED Bedroom Cove Light on the WLED light."""
    add_wled(hass)
    entry = sunrise_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def call(
    hass: HomeAssistant, domain: str, service: str, entity_id: str, **data: Any
) -> None:
    """Call an action on an entity and wait for it."""
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )


async def end(
    hass: HomeAssistant, player: FakePlayer, failure: BaseException | None = None
) -> None:
    """End a player's turn and let the coordinator see it."""
    player.end(failure)
    await hass.async_block_till_done(wait_background_tasks=True)


async def finish(hass: HomeAssistant, player: FakePlayer) -> None:
    """Let a sunrise reach its end."""
    player.finish(Outcome.COMPLETED)
    await end(hass, player)


def state(hass: HomeAssistant, entity_id: str) -> str:
    """An entity's state."""
    current = hass.states.get(entity_id)
    assert current is not None
    return current.state


def level(brightness: int, maximum: float = 100) -> float:
    """What a brightness comes to with a maximum in percent."""
    return Scale(LEVELS, 2.55 * maximum).level(brightness)


def peak(percent: float, maximum: float = 255) -> float:
    """The end of a sunrise, as a share of the maximum that WLED can show."""
    return closest(maximum * percent / 100, LEVELS) / maximum


async def look(hass: HomeAssistant, seconds: float = 40) -> None:
    """Let the coordinator look at the light again."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


def shown(hass: HomeAssistant) -> int | None:
    """The light's brightness, None while it's off."""
    current = hass.states.get(LIGHT)
    assert current is not None
    brightness: int | None = current.attributes.get("brightness")
    assert (current.state == "on") is (brightness is not None)
    return brightness


async def test_flow(hass: HomeAssistant, probe: AsyncMock) -> None:
    """Picking a WLED light creates an entry keyed by its MAC."""
    wled = add_wled(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"wled_entry": wled.entry_id}
    )
    assert probe.call_args.args[0].host == HOST
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Bedroom"
    assert result["data"] == {}
    assert result["options"] == {"calibration": DEFAULT_CALIBRATION}
    assert result["result"].unique_id == UNIQUE_ID


async def test_flow_form_as_the_frontend_gets_it(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """The form lists the WLED lights not yet set up, by device name, in a select."""
    await setup_entry(hass)
    kitchen = add_wled(hass, unique_id="112233445566")
    devices = dr.async_get(hass)
    [device] = dr.async_entries_for_config_entry(devices, kitchen.entry_id)
    devices.async_update_device(device.id, name_by_user="Kitchen cabinet")
    hall = MockConfigEntry(
        domain="wled", unique_id="665544332211", title="Hall", data={"host": HOST}
    )
    hall.add_to_hass(hass)
    assert await async_setup_component(hass, "config", {})
    client = await hass_client()
    response = await client.post(
        "/api/config/config_entries/flow", json={"handler": DOMAIN}
    )
    [field] = (await response.json())["data_schema"]
    assert field["name"] == "wled_entry" and field["required"]
    assert field["selector"]["select"]["options"] == [
        {"value": hall.entry_id, "label": "Hall"},
        {"value": kitchen.entry_id, "label": "Kitchen cabinet"},
    ]


async def test_flow_needs_the_wled_integration(hass: HomeAssistant) -> None:
    """Without a WLED light there's nothing to pick."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_wled"


async def test_flow_wled_entry_gone(hass: HomeAssistant) -> None:
    """A WLED entry deleted while the form is open can't be reached."""
    wled = add_wled(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch.object(hass.config_entries, "async_get_entry", return_value=None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"wled_entry": wled.entry_id}
        )
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        (WledError("x"), "cannot_connect"),
        ((INFO, {}, {Problem.NO_WHITE}), "no_white"),
        ((INFO, {}, {Problem.REALTIME_OFF, Problem.AUTO_WHITE}), "realtime_off"),
    ],
)
async def test_flow_errors(
    hass: HomeAssistant, probe: AsyncMock, outcome: Any, error: str
) -> None:
    """A light that can't show the sunrise is refused until it's fixed; other settings don't block."""
    wled = add_wled(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    if isinstance(outcome, Exception):
        probe.side_effect = outcome
    else:
        probe.return_value = outcome
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"wled_entry": wled.entry_id}
    )
    assert result["errors"] == {"base": error}
    probe.side_effect, probe.return_value = None, (INFO, {}, {Problem.AUTO_WHITE})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"wled_entry": wled.entry_id}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_flow_all_configured(hass: HomeAssistant) -> None:
    """With every light set up, there's nothing to pick."""
    await setup_entry(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert (
        result["type"] is FlowResultType.ABORT and result["reason"] == "all_configured"
    )


async def test_flow_already_configured(hass: HomeAssistant) -> None:
    """A light set up elsewhere while the form is open is set up once."""
    wled = add_wled(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    sunrise_entry(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"wled_entry": wled.entry_id}
    )
    assert (
        result["type"] is FlowResultType.ABORT
        and result["reason"] == "already_configured"
    )


async def test_options_flow_reloads(hass: HomeAssistant) -> None:
    """New calibration takes effect through a reload."""
    entry = await setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"calibration": CALIBRATION}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.weights == (1, 2, 3, 4)


async def test_entities_and_device(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """One device per light, named after it, with its entities."""
    entry = await setup_entry(hass)
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.identifiers == {(DOMAIN, UNIQUE_ID)}
    assert device.name == "Bedroom Light"
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert {e.entity_id: e.unique_id for e in entries} == {
        entity_id: f"{UNIQUE_ID}_{key}" for entity_id, (key, _, _) in ENTITIES.items()
    }
    assert {e.device_id for e in entries} == {device.id}
    for entity_id, (_, name, value) in ENTITIES.items():
        current = hass.states.get(entity_id)
        assert current is not None
        assert (current.name, current.state) == (name, value)
    categories = {e.entity_id: e.entity_category for e in entries if e.entity_category}
    assert categories == {
        DURATION: EntityCategory.CONFIG,
        PEAK: EntityCategory.CONFIG,
        MAXIMUM: EntityCategory.CONFIG,
        USUAL: EntityCategory.CONFIG,
        OUTCOME: EntityCategory.DIAGNOSTIC,
    }
    duration = hass.states.get(DURATION)
    assert duration is not None
    assert duration.attributes["device_class"] == "duration"
    assert duration.attributes["unit_of_measurement"] == "s"
    assert (duration.attributes["min"], duration.attributes["max"]) == (1, 3600)
    outcome = hass.states.get(OUTCOME)
    assert outcome is not None
    assert outcome.attributes["device_class"] == "enum"
    assert outcome.attributes["options"] == list(Outcome)


async def test_device_goes_with_the_entry(hass: HomeAssistant) -> None:
    """The device isn't deletable on its own; deleting the entry deletes it."""
    entry = await setup_entry(hass)
    assert not entry.supports_remove_device
    await hass.config_entries.async_remove(entry.entry_id)
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)


async def test_switch_and_settings(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """The switch plays a sunrise with the device's settings and stops it."""
    await setup_entry(hass)
    await call(hass, "number", "set_value", DURATION, value=1200)
    await call(hass, "switch", "turn_on", SWITCH)
    [player] = players
    assert player.client.host == HOST
    assert player.spec == RunSpec(duration_s=1200)
    assert player.params.peak == peak(80)
    assert player.params.weights == tuple(DEFAULT_CALIBRATION.values())
    assert state(hass, SWITCH) == "on" and state(hass, PROGRESS) == "0.0"
    player.progress(0.5, 11.4)
    assert state(hass, PROGRESS) == "50.0"
    await call(hass, "switch", "turn_on", SWITCH)
    assert len(players) == 1
    with pytest.raises(HomeAssistantError, match="already running"):
        await call(hass, "button", "press", PREVIEW)
    await call(hass, "switch", "turn_off", SWITCH)
    assert state(hass, SWITCH) == "off" and state(hass, PROGRESS) == "unknown"
    assert state(hass, OUTCOME) == "stopped"
    await call(hass, "switch", "turn_on", SWITCH)
    assert len(players) == 1 and player.spec == RunSpec(duration_s=1200)
    await call(hass, "switch", "turn_off", SWITCH)
    await end(hass, player)
    await call(hass, "switch", "turn_off", SWITCH)
    assert len(players) == 1


async def test_start_action(hass: HomeAssistant, players: list[FakePlayer]) -> None:
    """wled_bedroom_cove_light.start takes minutes and percent, defaulting to the device's settings."""
    await setup_entry(hass)
    await call(hass, DOMAIN, "start_sunrise", SWITCH, duration=5, peak=50)
    assert players[-1].spec == RunSpec(duration_s=300)
    assert players[-1].params.peak == peak(50)
    await finish(hass, players[-1])
    assert state(hass, OUTCOME) == "completed"
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert players[-1].spec == RunSpec(duration_s=900)
    assert players[-1].params.peak == peak(80)


async def test_preview(hass: HomeAssistant, players: list[FakePlayer]) -> None:
    """Preview plays a 30-second sunrise, holds it, then goes back."""
    await setup_entry(hass)
    await call(hass, "button", "press", PREVIEW)
    assert players[-1].spec == RunSpec(duration_s=30, hold_s=5)


@pytest.mark.parametrize("failure", [WledError("gone"), RuntimeError("bug")])
async def test_run_fails(
    hass: HomeAssistant, players: list[FakePlayer], failure: Exception
) -> None:
    """A failed run ends as an error and frees the light."""
    entry = await setup_entry(hass)
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    await end(hass, players[-1], failure)
    assert state(hass, OUTCOME) == "error" and state(hass, SWITCH) == "off"
    assert entry.runtime_data.last_error == (
        "gone" if isinstance(failure, WledError) else None
    )


async def test_start_checks_the_light(
    hass: HomeAssistant, probe: AsyncMock, players: list[FakePlayer]
) -> None:
    """Each start checks the light: unreachable or unable fails, and settings become repairs."""
    entry = await setup_entry(hass)
    issues = ir.async_get(hass)
    probe.side_effect = WledError("down")
    with pytest.raises(
        HomeAssistantError, match="Could not reach the WLED device at 192.0.2.7"
    ):
        await call(hass, DOMAIN, "start_sunrise", SWITCH)
    probe.side_effect, probe.return_value = (
        None,
        (INFO, {}, {Problem.REALTIME_OFF, Problem.GAMMA_APPLIED}),
    )
    with pytest.raises(HomeAssistantError, match="Receive UDP realtime is off"):
        await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert players == []
    realtime = issues.async_get_issue(DOMAIN, f"realtime_off_{entry.entry_id}")
    gamma = issues.async_get_issue(DOMAIN, f"gamma_applied_{entry.entry_id}")
    assert realtime is not None and realtime.severity is ir.IssueSeverity.ERROR
    assert gamma is not None and gamma.severity is ir.IssueSeverity.WARNING
    probe.return_value = (INFO, {}, {Problem.GAMMA_APPLIED})
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert len(players) == 1
    assert issues.async_get_issue(DOMAIN, f"realtime_off_{entry.entry_id}") is None
    assert issues.async_get_issue(DOMAIN, f"gamma_applied_{entry.entry_id}") is not None


async def test_setup_checks_the_light(hass: HomeAssistant, probe: AsyncMock) -> None:
    """Setup retries an unreachable light, refuses one without white, and raises repairs."""
    add_wled(hass)
    entry = sunrise_entry(hass)
    probe.side_effect = WledError("down")
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    probe.side_effect, probe.return_value = None, (INFO, {}, {Problem.NO_WHITE})
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    probe.return_value = (INFO, {}, {Problem.MAIN_SEGMENT_ONLY})
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"main_segment_only_{entry.entry_id}"
        )
        is not None
    )


async def test_blocked_stream_raises_a_repair(
    hass: HomeAssistant, players: list[FakePlayer], probe: AsyncMock
) -> None:
    """A stream that never arrives raises a repair, cleared by one that does, and by removing the entry."""
    probe.return_value = (INFO, {"if": {"sync": {"port0": 21000}}}, set())
    entry = await setup_entry(hass)
    issues = ir.async_get(hass)
    issue_id = f"stream_blocked_{entry.entry_id}"
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    await end(hass, players[-1], WledNotLive("blocked"))
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders == {
        "name": "Bedroom",
        "host": HOST,
        "port": "21000",
    }
    assert (
        state(hass, OUTCOME) == "error" and entry.runtime_data.last_error == "blocked"
    )

    await call(hass, "light", "turn_on", LIGHT)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    players[-1].kw["on_live"]()
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    await end(hass, players[-1])

    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    await end(hass, players[-1], WledNotLive("blocked"))
    await hass.config_entries.async_remove(entry.entry_id)
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_unload_cancels_the_run(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """Unloading cancels the running sunrise, which goes back to what showed before."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    await call(hass, "switch", "turn_on", SWITCH)
    assert coordinator.sunrise_running
    await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert players[-1].ended.cancelled()


async def test_stopping_home_assistant_cancels_the_run(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """Home Assistant waits until the light is left in order, whether or not anything is drawn."""
    await setup_entry(hass)
    kitchen = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11:22:33:44:55:66",
        title="Kitchen",
        data={},
        options={"calibration": DEFAULT_CALIBRATION},
    )
    kitchen.add_to_hass(hass)
    add_wled(hass, unique_id="112233445566")
    await hass.config_entries.async_setup(kitchen.entry_id)
    await call(hass, "light", "turn_on", LIGHT)
    await hass.async_stop(force=True)
    assert players[-1].ended.cancelled()


async def test_follows_the_wled_integration(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """The light is found by MAC in the WLED integration, at whatever address it has now."""
    entry = sunrise_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    add_wled(hass, unique_id="AABBCCDDEEFF", host="wled-new.local")
    add_wled(hass, unique_id="001122334455", host="someone-else.local")
    await hass.config_entries.async_reload(entry.entry_id)
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert players[-1].client.host == "wled-new.local"


async def test_streams_to_the_port_that_wled_has(
    hass: HomeAssistant, players: list[FakePlayer], probe: AsyncMock
) -> None:
    """It's in the settings, which are read at setup and before each sunrise."""
    for port in (21000, 22000):
        probe.return_value = (INFO, {"if": {"sync": {"port0": port}}}, set())
        if not players:
            await setup_entry(hass)
            await call(hass, "light", "turn_on", LIGHT)
        else:
            await call(hass, DOMAIN, "start_sunrise", SWITCH)
        assert players[-1].client.udp_port == port
        players[-1].finish(Outcome.COMPLETED)
        await end(hass, players[-1])


async def test_wled_gone_while_loaded(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """A light that left the WLED integration can't start."""
    await setup_entry(hass)
    [wled] = hass.config_entries.async_entries("wled")
    hass.config_entries.async_update_entry(wled, unique_id="001122334455")
    with pytest.raises(HomeAssistantError, match="isn't in the WLED integration"):
        await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert players == []


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    probe: AsyncMock,
) -> None:
    """Diagnostics show the settings, the last run and the light's report, without its address."""
    entry = await setup_entry(hass)
    probe.return_value = (
        INFO,
        {"if": {"live": {"en": True, "mso": True}}},
        {Problem.MAIN_SEGMENT_ONLY},
    )
    assert await get_diagnostics_for_config_entry(hass, hass_client, entry) == {
        "options": {"calibration": DEFAULT_CALIBRATION},
        "settings": {
            "maximum_pct": 100.0,
            "turn_on_pct": 100.0,
            "sunrise_s": 900.0,
            "sunrise_peak_pct": 80.0,
        },
        "state": {"level": 0, "sunrise_progress": None, "last_sunrise": None},
        "sunrise_running": False,
        "last_error": None,
        "device": {
            "info": {**INFO, "ip": "**REDACTED**", "mac": "**REDACTED**"},
            "realtime": {"en": True, "mso": True},
            "problems": ["main_segment_only"],
        },
    }
    probe.side_effect = WledError("down")
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["device"] == {"error": "down"}
    [wled] = hass.config_entries.async_entries("wled")
    hass.config_entries.async_update_entry(wled, unique_id="001122334455")
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["device"] == {"error": "not in the WLED integration"}


async def configure(hass: HomeAssistant, maximum: float, usual: float) -> None:
    """Set how bright the light gets, and how bright it turns on."""
    await call(hass, "number", "set_value", MAXIMUM, value=maximum)
    await call(hass, "number", "set_value", USUAL, value=usual)


async def test_light_turns_on_and_off(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """Brightness is a share of the maximum, and shows as it was asked for."""
    await setup_entry(hass)
    await configure(hass, 80, 68)
    await call(hass, "light", "turn_on", LIGHT)
    assert shown(hass) == 173  # 68 % of 255
    await call(hass, "light", "turn_on", LIGHT, brightness=255)
    assert shown(hass) == 255
    await call(hass, "light", "turn_on", LIGHT, brightness=3)
    assert shown(hass) == 3
    await call(hass, "light", "turn_off", LIGHT)
    assert shown(hass) is None
    [player] = players
    usual, full, low, off = player.fades
    assert (full, low, off) == (205, 0.25, 0)  # 204 isn't in the gamma table
    assert usual == level(173, 80) == 114
    assert (player.kw["usual"], player.kw["maximum"]) == (usual, full)
    await call(hass, "number", "set_value", USUAL, value=20)
    assert player.usual == level(51, 80)
    await call(hass, "number", "set_value", MAXIMUM, value=50)
    assert player.usual == level(51, 50)


async def test_dimmest_steps(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """Each percent is a step, which shows as asked for, and close to that after a restart."""
    entry = await setup_entry(hass)
    await configure(hass, 80, 1)
    for percent, expected in enumerate((0.25, 0.5, 1, 1.5, 2.5, 3), 1):
        await call(hass, "light", "turn_on", LIGHT, brightness_pct=percent)
        asked = shown(hass)
        assert asked == round(2.55 * percent)
        assert players[-1].fades[-1] == expected
        light.state = holding(expected)
        await end(hass, players[-1])
        assert shown(hass) == asked
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await call(hass, "number", "set_value", MAXIMUM, value=80)
        after = shown(hass)
        assert after is not None and round(after / 2.55) == percent
    light.state = plain(0, 0, 0, 0, on=False)
    await look(hass)
    await call(hass, "number", "set_value", USUAL, value=1)
    await call(hass, "light", "turn_on", LIGHT)
    assert players[-1].fades == [0.25] and shown(hass) == 3


async def test_light_that_is_off_stays_alone(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """There's nothing to draw when a dark light is turned off."""
    await setup_entry(hass)
    await call(hass, "light", "turn_off", LIGHT)
    assert players == [] and shown(hass) is None


async def test_light_during_a_sunrise(
    hass: HomeAssistant, players: list[FakePlayer]
) -> None:
    """The light shows how bright the sunrise is; turning it on keeps that and ends the sunrise."""
    await setup_entry(hass)
    await configure(hass, 80, 68)
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert shown(hass) == 3 and state(hass, SWITCH) == "on"
    [player] = players
    player.progress(0.1, 0.04)
    assert shown(hass) == 3
    await call(hass, "light", "turn_on", LIGHT)
    assert shown(hass) == 3 and player.fades[-1] == 0.25

    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    player.progress(0.8, 101.5)
    assert shown(hass) == 161
    await call(hass, "light", "turn_on", LIGHT)
    assert shown(hass) == 161 and state(hass, SWITCH) == "off"
    assert state(hass, OUTCOME) == "interrupted" and abs(player.fades[-1] - 102) <= 1

    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    player.progress(1.0, 551.0)
    assert shown(hass) == 255
    await call(hass, "light", "turn_on", LIGHT)
    assert shown(hass) == 255 and player.fades[-1] == 205

    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    player.progress(0.8, 101.5)
    await call(hass, "light", "turn_on", LIGHT, brightness=40)
    assert shown(hass) == 40 and state(hass, SWITCH) == "off"

    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    await call(hass, "light", "turn_off", LIGHT)
    assert shown(hass) is None and state(hass, SWITCH) == "off"
    assert player.fades[-1] == 0


@pytest.mark.parametrize(
    ("service", "data", "post", "brightness"),
    [
        (
            "turn_on",
            {"brightness": 100},
            {"bri": level(100), "tt": 7, "bs": 0},
            100,
        ),
        ("turn_on", {"brightness": 3}, {"bri": 1, "tt": 7, "bs": 0}, 3),
        ("turn_off", {}, {"on": False, "tt": 14, "bs": 0}, None),
        ("turn_on", {}, {"on": True, "bri": 255, "tt": 7, "bs": 4}, 255),
    ],
)
async def test_effects_are_faded_by_wled(
    hass: HomeAssistant,
    players: list[FakePlayer],
    light: FakeLight,
    service: str,
    data: dict[str, Any],
    post: dict[str, Any],
    brightness: int | None,
) -> None:
    """An effect keeps its colors when its brightness changes; just turning on brings warm white."""
    light.state = {**STATE, "on": True}
    await setup_entry(hass)
    before = shown(hass)
    assert before is not None and abs(level(before) - 77) <= 1
    await call(hass, "light", service, LIGHT, **data)
    assert players == [] and shown(hass) == brightness
    [body] = light.posts
    assert post.items() <= body.items()
    assert ("seg" in body) is (service == "turn_on" and not data)
    if "seg" not in body:
        light.state.update(body)
        await look(hass)
        assert shown(hass) == brightness
    light.state["on"] = light.deaf = True
    with pytest.raises(HomeAssistantError, match="Could not reach the WLED device"):
        await call(hass, "light", service, LIGHT, **data)


async def test_warm_white_replaces_a_brighter_effect(
    hass: HomeAssistant, light: FakeLight
) -> None:
    """Like any decrease, that starts in the middle."""
    light.state = {**STATE, "on": True}
    await setup_entry(hass)
    await call(hass, "number", "set_value", USUAL, value=20)
    await call(hass, "light", "turn_on", LIGHT)
    assert {"tt": 7, "bs": 5}.items() <= light.posts[-1].items()


async def test_light_follows_wled(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """A change made elsewhere shows once the WLED integration reports it, or by the next look."""
    add_wled(hass)
    [wled] = hass.config_entries.async_entries("wled")
    registry = er.async_get(hass)
    main = registry.async_get_or_create(
        "light", "wled", "aabbccddeeff", config_entry=wled
    ).entity_id
    override, preset = (
        registry.async_get_or_create(
            "select", "wled", f"aabbccddeeff_{key}", config_entry=wled
        ).entity_id
        for key in ("live_override", "preset")
    )
    add_wled(hass, unique_id="001122334455")
    entry = sunrise_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert shown(hass) is None

    light.state = plain(0, 0, 0, 255, bri=139)
    hass.states.async_set(main, "on")
    await hass.async_block_till_done()
    await look(hass, 2)
    current = shown(hass)
    assert current is not None and abs(level(current) - 139) <= 1

    light.state = plain(0, 0, 0, 0, on=False)
    await look(hass)
    assert shown(hass) is None

    await call(hass, "light", "turn_on", LIGHT, brightness=200)
    asked, player = light.asked, players[-1]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=90))
    await hass.async_block_till_done()
    assert player.looks == 0
    hass.states.async_set(main, "off")
    await look(hass, 120)
    assert light.asked == asked and shown(hass) == 200 and player.looks == 1
    hass.states.async_set(preset, "On")
    hass.states.async_set(override, "1")
    await hass.async_block_till_done()
    assert player.looks == 2
    await end(hass, players[-1])
    assert shown(hass) is None

    asked = light.asked
    await hass.async_stop(force=True)
    hass.states.async_set(main, "on")
    await look(hass, 2)
    assert light.asked == asked


async def test_light_that_cannot_be_reached(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """The light is unavailable until it answers again; starting a sunrise fails out loud."""
    await setup_entry(hass)
    light.down = True
    with pytest.raises(HomeAssistantError, match="Could not reach the WLED device"):
        await call(hass, "light", "turn_on", LIGHT)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=40))
    await hass.async_block_till_done()
    assert state(hass, LIGHT) == "unavailable" and state(hass, SWITCH) == "off"
    with pytest.raises(HomeAssistantError, match="Could not reach the WLED device"):
        await call(hass, DOMAIN, "start_sunrise", SWITCH)
    assert players == []
    light.down = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=50))
    await hass.async_block_till_done()
    assert shown(hass) is None and state(hass, LIGHT) == "off"


async def test_new_maximum_shows_at_once(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """The light keeps its brightness, whoever set it, so its level moves with the maximum."""
    await setup_entry(hass)
    await call(hass, "number", "set_value", MAXIMUM, value=90)
    assert players == []
    await call(hass, "light", "turn_on", LIGHT, brightness=255)
    await call(hass, "number", "set_value", MAXIMUM, value=60)
    [player] = players
    assert len(player.fades) == 2 and abs(player.fades[-1] - 153) <= 1
    assert player.limits == [player.fades[-1]]
    assert shown(hass) == 255
    light.state = holding(player.fades[-1])
    await end(hass, player)
    assert shown(hass) == 255

    light.state = plain(0, 0, 0, 255, bri=100)
    await look(hass)
    kept = shown(hass)
    assert kept is not None and abs(level(kept, 60) - 100) <= 1
    await call(hass, "number", "set_value", MAXIMUM, value=80)
    assert players[-1].fades == [level(kept, 80)] and shown(hass) == kept
    light.state = holding(level(kept, 80))
    await end(hass, players[-1])

    light.state["on"] = False
    await look(hass, 80)
    await call(hass, "number", "set_value", MAXIMUM, value=70)
    assert len(players) == 2 and shown(hass) is None
    light.state["on"] = True
    await look(hass, 120)
    brighter = shown(hass)
    assert brighter is not None and brighter > kept
    assert abs(level(brighter, 70) - level(kept, 80)) <= 1


async def test_new_maximum_during_and_after_a_sunrise(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """The sunrise goes on, and its final color stays, both with their share of the maximum."""
    await setup_entry(hass)
    await configure(hass, 80, 68)
    await call(hass, DOMAIN, "start_sunrise", SWITCH)
    [player] = players
    assert player.kw["maximum"] == 205 and player.params.peak == peak(80, 205)
    player.progress(0.8, 101.5)
    assert shown(hass) == 161
    await call(hass, "number", "set_value", MAXIMUM, value=40)
    assert player.limits == [level(255, 40)] and player.fades == []
    now = shown(hass)
    assert now is not None and abs(level(now, 40) - 50) <= 1
    assert state(hass, SWITCH) == "on"
    light.state = plain(154, 154, 154, 154)
    await finish(hass, player)
    assert shown(hass) == 255

    await call(hass, "number", "set_value", MAXIMUM, value=60)
    player = players[-1]
    assert player.kw["maximum"] == level(255, 40)
    assert player.limits == [level(255, 60)] and player.fades == []
    assert shown(hass) == 255 and state(hass, OUTCOME) == "completed"


async def test_new_maximum_of_an_effect(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """WLED dims it."""
    light.state = {**STATE, "on": True, "bri": 255}
    await setup_entry(hass)
    await call(hass, "number", "set_value", MAXIMUM, value=80)
    assert light.posts == [{"bri": 205, "tt": 7, "bs": 0}]
    assert players == [] and shown(hass) == 255


async def test_new_maximum_just_after_the_light_went_off(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """A light that was turned off elsewhere, which nobody noticed yet, stays off."""
    light.state = plain(0, 0, 0, 255)
    await setup_entry(hass)
    light.state["on"] = False
    await call(hass, "number", "set_value", MAXIMUM, value=80)
    assert players[-1].fades == [] and light.posts == []
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=40))
    await hass.async_block_till_done()
    assert shown(hass) is None


async def test_new_maximum_out_of_reach(
    hass: HomeAssistant, players: list[FakePlayer], light: FakeLight
) -> None:
    """It's kept for later, but whoever set it learns that the light doesn't follow."""
    light.state = plain(0, 0, 0, 255)
    await setup_entry(hass)
    light.down = True
    with pytest.raises(HomeAssistantError, match="Could not reach the WLED device"):
        await call(hass, "number", "set_value", MAXIMUM, value=80)
    assert players == [] and state(hass, MAXIMUM) == "80.0"


async def test_settings_are_restored(hass: HomeAssistant) -> None:
    """The numbers survive a restart, and are there before the light."""
    values = {DURATION: 1200.0, MAXIMUM: 80.0, USUAL: 68.0}
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(entity_id, str(value)),
                {
                    "native_max_value": 100,
                    "native_min_value": 1,
                    "native_step": 1,
                    "native_unit_of_measurement": "%",
                    "native_value": value,
                },
            )
            for entity_id, value in values.items()
        ],
    )
    maximum: list[float] = []

    @callback
    def light_changed(_: Event[EventStateChangedData]) -> None:
        [entry] = hass.config_entries.async_entries(DOMAIN)
        maximum.append(entry.runtime_data.settings.maximum_pct)

    async_track_state_change_event(hass, LIGHT, light_changed)
    entry = await setup_entry(hass)
    assert maximum[0] == 80
    for entity_id, value in values.items():
        assert state(hass, entity_id) == str(value)
    settings = entry.runtime_data.settings
    assert (settings.maximum_pct, settings.turn_on_pct) == (80, 68)
    assert settings.sunrise_peak_pct == 80


async def test_duration_saved_in_minutes(hass: HomeAssistant) -> None:
    """Until 0.7.0 the duration was in minutes, and that's how it was saved."""
    saved = {
        "native_max_value": 60,
        "native_min_value": 1,
        "native_step": 1,
        "native_unit_of_measurement": "min",
        "native_value": 20.0,
    }
    mock_restore_cache_with_extra_data(hass, [(State(DURATION, "20.0"), saved)])
    entry = await setup_entry(hass)
    assert state(hass, DURATION) == "1200.0"
    assert entry.runtime_data.settings.sunrise_s == 1200


async def test_no_segments(hass: HomeAssistant, light: FakeLight) -> None:
    """Without segments there's nothing to draw on."""
    light.state["seg"] = []
    add_wled(hass)
    entry = sunrise_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
