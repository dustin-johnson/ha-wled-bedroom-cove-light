"""How bright the light gets, and how long and bright a sunrise is by default."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntityDescription,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import Settings, SmoothLightConfigEntry
from .entity import SmoothLightEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SmoothLightNumberEntityDescription(NumberEntityDescription):
    """A number backed by one of the coordinator's settings."""

    value_fn: Callable[[Settings], float]
    set_fn: Callable[[Settings, float], Settings]


NUMBERS = (
    SmoothLightNumberEntityDescription(
        key="sunrise_duration",
        translation_key="sunrise_duration",
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.BOX,
        native_min_value=1,
        native_max_value=60,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda s: s.sunrise_minutes,
        set_fn=lambda s, v: replace(s, sunrise_minutes=v),
    ),
    SmoothLightNumberEntityDescription(
        key="sunrise_peak",
        translation_key="sunrise_peak",
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.BOX,
        native_min_value=1,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda s: s.sunrise_peak_pct,
        set_fn=lambda s, v: replace(s, sunrise_peak_pct=v),
    ),
    SmoothLightNumberEntityDescription(
        key="maximum_brightness",
        translation_key="maximum_brightness",
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.SLIDER,
        native_min_value=10,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda s: s.maximum_pct,
        set_fn=lambda s, v: replace(s, maximum_pct=v),
    ),
    SmoothLightNumberEntityDescription(
        key="turn_on_brightness",
        translation_key="turn_on_brightness",
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.SLIDER,
        native_min_value=1,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda s: s.turn_on_pct,
        set_fn=lambda s, v: replace(s, turn_on_pct=v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmoothLightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the numbers."""
    async_add_entities(SmoothLightNumber(entry.runtime_data, d) for d in NUMBERS)


class SmoothLightNumber(SmoothLightEntity, RestoreNumber):
    """A setting, restored after a restart."""

    entity_description: SmoothLightNumberEntityDescription

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (
            last := await self.async_get_last_number_data()
        ) and last.native_value is not None:
            coordinator = self.coordinator
            coordinator.settings = self.entity_description.set_fn(
                coordinator.settings, last.native_value
            )
            coordinator.async_update_listeners()

    @property
    @override
    def native_value(self) -> float:
        return self.entity_description.value_fn(self.coordinator.settings)

    @override
    async def async_set_native_value(self, value: float) -> None:
        set_fn = self.entity_description.set_fn
        await self.coordinator.async_set(set_fn(self.coordinator.settings, value))
