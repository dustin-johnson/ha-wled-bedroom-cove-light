"""One strip: its settings, whatever is being drawn on it, and the state its entities show."""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial
import logging
import math
from typing import Any, override

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HassJob,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import (
    DeviceEntryType,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CALIBRATION,
    CONF_LUX,
    DEFAULT_CALIBRATION,
    DEFAULT_SUNRISE_MINUTES,
    DEFAULT_SUNRISE_PEAK_PCT,
    DOMAIN,
    ISSUE_STREAM_BLOCKED,
    WLED_DOMAIN,
)
from .picture import level_of
from .player import Outcome, Player, RunSpec
from .sunrise import Params, Renderer
from .wled import (
    BLOCKING,
    Json,
    Problem,
    Strip,
    WledClient,
    WledError,
    WledNotLive,
    gamma_table,
    probe,
    reachable,
)

_LOGGER = logging.getLogger(__name__)

type CoveLightConfigEntry = ConfigEntry[CoveLightCoordinator]

SETTING_ISSUES = tuple(
    p for p in Problem if p is not Problem.NO_WHITE
)  # NO_WHITE fails setup instead
ISSUES = (ISSUE_STREAM_BLOCKED, *SETTING_ISSUES)

POLL = timedelta(seconds=30)  # for changes the WLED integration didn't see
RETRY_S = 5.0
FOLLOW_S = (
    1.0  # after a change in the WLED integration, which often comes in several parts
)


def issue_id(key: str, entry: ConfigEntry) -> str:
    """Repair issue id for this entry."""
    return f"{key}_{entry.entry_id}"


def _failure(key: str, **placeholders: str) -> UpdateFailed:
    """An error for whoever asked, an action or an update."""
    return UpdateFailed(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
        retry_after=RETRY_S,
    )


@dataclass(frozen=True, kw_only=True)
class CoveLightData:
    """What the entities show."""

    level: int = 0  # drive of the white LEDs out of 255, or what would be as bright
    sunrise_progress: float | None = None  # 0..1 while one runs
    last_sunrise: Outcome | None = None


@dataclass(frozen=True, kw_only=True)
class Settings:
    """The number entities restore these."""

    maximum_pct: float = 100.0  # drive that no color channel goes above
    turn_on_pct: float = 100.0  # brightness when the light is just turned on
    sunrise_minutes: float = DEFAULT_SUNRISE_MINUTES  # of one started without its own
    sunrise_peak_pct: float = DEFAULT_SUNRISE_PEAK_PCT  # of the maximum


class CoveLightCoordinator(DataUpdateCoordinator[CoveLightData]):
    """Fades one WLED light and plays sunrises on it, and tells the entities about it."""

    config_entry: CoveLightConfigEntry

    def __init__(self, hass: HomeAssistant, entry: CoveLightConfigEntry) -> None:
        """Set up from the entry's calibration; nothing is running yet."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=POLL,
            request_refresh_debouncer=Debouncer[Coroutine[Any, Any, None]](
                hass, _LOGGER, cooldown=FOLLOW_S, immediate=False
            ),
            always_update=False,
        )
        assert entry.unique_id is not None  # the config flow sets the MAC
        self.mac = entry.unique_id
        cal = entry.options.get(CONF_CALIBRATION, DEFAULT_CALIBRATION)
        red, green, blue, white = (float(cal[k]) for k in CONF_LUX)
        self.weights = (red, green, blue, white)
        self.settings = Settings()
        self.last_error: str | None = None
        self.data = CoveLightData()
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.mac)},
            entry_type=DeviceEntryType.SERVICE,
            translation_key="light",
            translation_placeholders={"name": entry.title},
        )
        self._gamma: list[int] | None = None
        self._asked = 0  # brightness the light was last set to
        self._player: Player | None = None
        self._drawing: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @property
    def host(self) -> str | None:
        """The WLED integration's address for the light with this entry's MAC."""
        for wled in self.hass.config_entries.async_entries(WLED_DOMAIN):
            if wled.unique_id and format_mac(wled.unique_id) == self.mac:
                return str(wled.data[CONF_HOST])
        return None

    @property
    def sunrise_running(self) -> bool:
        """Whether a sunrise is playing."""
        return self.data.sunrise_progress is not None

    @property
    def brightness(self) -> int:
        """Brightness of the light out of 255: as it was asked for, while that's what it shows."""
        level = self.data.level
        return self._asked if self._as_asked else self._brightness(level)

    @property
    def _as_asked(self) -> bool:
        return self._level(self._asked) == self.data.level

    @property
    def _usual(self) -> int:
        return max(1, round(255 * self.settings.turn_on_pct / 100))

    def _level(self, brightness: int) -> int:
        if not brightness:
            return 0
        level = max(1, round(brightness * self.settings.maximum_pct / 100))
        return reachable(level, self._gamma)

    def _brightness(self, level: int) -> int:
        return min(255, math.ceil(level * 100 / self.settings.maximum_pct))

    def client(self, host: str) -> WledClient:
        """A client for the light, on Home Assistant's shared HTTP session."""
        return WledClient(async_get_clientsession(self.hass), host)

    def _reach(self) -> WledClient:
        if (host := self.host) is None:
            raise _failure("wled_missing")
        return self.client(host)

    async def _async_strip(self, client: WledClient) -> Strip:
        try:
            return Strip(await client.state(), self._gamma)
        except WledError as err:
            raise _failure("cannot_connect", host=client.host) from err

    @override
    async def _async_setup(self) -> None:
        if (host := self.host) is None:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="wled_missing"
            )
        try:
            _, cfg, problems = await probe(self.client(host))
        except WledError as err:
            raise _failure("cannot_connect", host=host) from err
        if Problem.NO_WHITE in problems:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key=Problem.NO_WHITE
            )
        self._gamma = gamma_table(cfg)
        self._async_update_issues(problems)

    @override
    async def _async_update_data(self) -> CoveLightData:
        """See what the light shows, unless it's being drawn on from here."""
        if self._player is None:
            strip = await self._async_strip(self._reach())
            if self._player is None:
                segments = list(strip.segments.values())
                level = level_of(strip.picture, segments, self.weights)
                return replace(
                    self.data, level=strip.bri if strip.effect else round(level)
                )
        return self.data

    @callback
    def async_follow(self) -> None:
        """Look again whenever the WLED integration sees the light change, until Home Assistant stops."""
        registry = er.async_get(self.hass)
        lights = [
            entity.entity_id
            for wled in self.hass.config_entries.async_entries(WLED_DOMAIN)
            if wled.unique_id and format_mac(wled.unique_id) == self.mac
            for entity in er.async_entries_for_config_entry(registry, wled.entry_id)
            if entity.domain == LIGHT_DOMAIN
        ]

        async def changed(_: Event[EventStateChangedData]) -> None:
            if self._player is None:
                await self.async_request_refresh()

        self.config_entry.async_on_unload(
            async_track_state_change_event(self.hass, lights, changed)
        )
        self.config_entry.async_on_unload(
            self.hass.async_add_shutdown_job(HassJob(self._async_finish))
        )

    async def _async_finish(self) -> None:
        """Leave the light in order; Home Assistant waits for this before it closes connections."""
        if self._drawing is not None:
            self._drawing.cancel()
            await asyncio.wait([self._drawing])

    async def async_set(self, settings: Settings) -> None:
        """Change the settings; what shows keeps its brightness, so a new maximum shows at once."""
        brightness, before, old = self.brightness, self._level(255), self.settings
        self.settings = settings
        self.async_update_listeners()
        if settings.maximum_pct != old.maximum_pct:
            await self._async_limit(brightness, before)

    async def _async_limit(self, brightness: int, before: int) -> None:
        """Have what shows follow from the maximum it was drawn with to the one that's set."""
        async with self._lock:
            if self._player is None and not brightness:
                return
            if (player := await self._async_take(brightness, before)) is None:
                return
            maximum = self._level(255)
            player.limit(maximum)
            if not player.warm:
                level = max(1, round(self.data.level * maximum / before))
                self.async_set_updated_data(replace(self.data, level=level))
            elif player.goal:
                player.fade(self._level(brightness))
                self._async_show(brightness)
            else:
                return
            self._async_draw(player)

    async def async_fade(self, brightness: int | None) -> None:
        """Fade to a brightness out of 255, ending a sunrise; None just turns the light on, 0 off."""
        async with self._lock:
            if (player := await self._async_take(brightness)) is None:
                return
            if brightness is None:
                kept = max(1, self._brightness(round(player.level)))
                brightness = self._usual if player.warm else kept
            player.fade(self._level(brightness))
            self._async_show(brightness)
            self._async_draw(player)

    async def _async_take(
        self, brightness: int | None, maximum: int | None = None
    ) -> Player | None:
        """Who draws now, or a new player; None if WLED does it, or there's nothing to do."""
        if self._player is not None:
            return self._player
        client = self._reach()
        strip = await self._async_strip(client)
        if strip.effect:
            await self._async_fade_effect(client, strip, brightness)
            return None
        if brightness == strip.bri == 0:
            self._async_show(0)
            return None
        return self._new_player(client, strip, maximum)

    async def _async_fade_effect(
        self, client: WledClient, strip: Strip, brightness: int | None
    ) -> None:
        """Have WLED do it, as only WLED knows what its effects look like."""
        state: Json
        if brightness is None:
            brightness = self._usual
            state = {**strip.white(self._level(brightness)), "tt": 7, "bs": 5}
        elif brightness:
            state = {"bri": self._level(brightness), "tt": 7, "bs": 0}
        else:
            state = {"on": False, "tt": 14, "bs": 0}
        try:
            await client.post(state)
        except WledError as err:
            raise _failure("cannot_connect", host=client.host) from err
        self._async_show(brightness)

    async def async_start_sunrise(
        self,
        duration_s: float,
        peak_pct: float | None = None,
        *,
        hold_s: float | None = None,
    ) -> None:
        """Check the light, then play a sunrise in the background."""
        async with self._lock:
            if self.sunrise_running:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="already_running"
                )
            client = self._reach()
            try:
                _, cfg, problems = await probe(client)
            except WledError as err:
                raise _failure("cannot_connect", host=client.host) from err
            self._async_update_issues(problems)
            if blocking := sorted(problems & BLOCKING):
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key=blocking[0]
                )
            self._gamma = gamma_table(cfg)
            if (player := self._player) is None:
                player = self._new_player(client, await self._async_strip(client))
            peak = self.settings.sunrise_peak_pct if peak_pct is None else peak_pct
            player.play(
                partial(Renderer, Params(peak=peak / 100, weights=self.weights)),
                RunSpec(duration_s=duration_s, hold_s=hold_s),
            )
            self.async_set_updated_data(
                replace(self.data, level=1, sunrise_progress=0.0)
            )
            self._async_draw(player)

    @callback
    def async_stop_sunrise(self) -> None:
        """Stop the sunrise and fade back to what showed before."""
        if self._player is not None:
            self._player.stop()

    @callback
    def _async_show(self, brightness: int) -> None:
        self._asked = brightness
        self.async_set_updated_data(replace(self.data, level=self._level(brightness)))

    def _new_player(
        self, client: WledClient, strip: Strip, maximum: int | None = None
    ) -> Player:
        return Player(
            client,
            strip,
            weights=self.weights,
            maximum=maximum or self._level(255),
            usual=self._level(self._usual),
            on_progress=self._async_on_progress,
            on_end=self._async_on_end,
        )

    @callback
    def _async_draw(self, player: Player) -> None:
        if self._player is None:
            self._player = player
            self._drawing = self.config_entry.async_create_background_task(
                self.hass, self._async_run(player), f"{DOMAIN} {self.name}"
            )

    async def _async_run(self, player: Player) -> None:
        stream_issue = issue_id(ISSUE_STREAM_BLOCKED, self.config_entry)
        self.last_error = None
        try:
            await player.run()
        except WledNotLive as err:
            self._failed(err)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                stream_issue,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_STREAM_BLOCKED,
                translation_placeholders={
                    "name": self.config_entry.title,
                    "host": player.client.host,
                },
            )
        except WledError as err:
            self._failed(err)
        except Exception:
            _LOGGER.exception("%s: drawing failed", self.name)
        finally:
            self._player = self._drawing = None
        if player.live_confirmed:
            ir.async_delete_issue(self.hass, DOMAIN, stream_issue)
        await self.async_refresh()

    def _failed(self, err: WledError) -> None:
        self.last_error = str(err)
        _LOGGER.warning("%s: %s", self.name, err)

    @callback
    def _async_on_progress(self, progress: float) -> None:
        assert self._player is not None
        level = max(1, round(self._player.level))
        self.async_set_updated_data(
            replace(self.data, level=level, sunrise_progress=progress)
        )

    @callback
    def _async_on_end(self, outcome: Outcome) -> None:
        assert self._player is not None
        level = round(self._player.goal)
        self.async_set_updated_data(
            replace(self.data, level=level, sunrise_progress=None, last_sunrise=outcome)
        )

    @callback
    def _async_update_issues(self, problems: set[Problem]) -> None:
        for problem in SETTING_ISSUES:
            key = issue_id(problem, self.config_entry)
            if problem not in problems:
                ir.async_delete_issue(self.hass, DOMAIN, key)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                key,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR
                if problem in BLOCKING
                else ir.IssueSeverity.WARNING,
                translation_key=problem,
                translation_placeholders={"name": self.config_entry.title},
            )
