"""The sunrise switch: on while a sunrise plays."""

from typing import Any, override

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SmoothLightConfigEntry
from .entity import SmoothLightEntity

PARALLEL_UPDATES = 0

SUNRISE = SwitchEntityDescription(key="sunrise", translation_key="sunrise")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmoothLightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the switch."""
    async_add_entities([SunriseSwitch(entry.runtime_data, SUNRISE)])


class SunriseSwitch(SmoothLightEntity, SwitchEntity):
    """On while a sunrise plays. Turning it off fades back to what the light showed before."""

    @property
    @override
    def is_on(self) -> bool:
        return self.coordinator.sunrise_running

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self.coordinator.sunrise_running:
            await self.coordinator.async_start_sunrise(
                self.coordinator.settings.sunrise_minutes * 60
            )

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.async_stop_sunrise()

    async def async_start(
        self, duration: float | None = None, peak: float | None = None
    ) -> None:
        """Handle the start_sunrise action: minutes and percent, defaulting to the light's settings."""
        minutes = (
            self.coordinator.settings.sunrise_minutes if duration is None else duration
        )
        await self.coordinator.async_start_sunrise(minutes * 60, peak)
