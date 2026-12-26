"""The strip as a dimmable warm white light."""

from typing import Any, override

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ColorMode,
    LightEntity,
    LightEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SmoothLightConfigEntry
from .entity import SmoothLightEntity

PARALLEL_UPDATES = 0

LIGHT = LightEntityDescription(key="light", translation_key="light", name=None)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmoothLightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the light."""
    async_add_entities([SmoothLight(entry.runtime_data, LIGHT)])


class SmoothLight(SmoothLightEntity, LightEntity):
    """Takes on, off or a brightness, and fades there."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    @property
    @override
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    @override
    def is_on(self) -> bool:
        return self.coordinator.data.level > 0

    @property
    @override
    def brightness(self) -> int:
        return self.coordinator.brightness

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_fade(kwargs.get(ATTR_BRIGHTNESS))

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_fade(0)
