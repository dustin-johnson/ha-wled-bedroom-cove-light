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

from .coordinator import CoveLightConfigEntry, Settings
from .entity import CoveLightEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class CoveLightNumberEntityDescription(NumberEntityDescription):
    """A number backed by one of the coordinator's settings."""

    value_fn: Callable[[Settings], float]
    set_fn: Callable[[Settings, float], Settings]


NUMBERS = (
    CoveLightNumberEntityDescription(
        key="sunrise_duration",
        translation_key="sunrise_duration",
        device_class=NumberDeviceClass.DURATION,
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.BOX,
        native_min_value=1,
        native_max_value=3600,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda s: s.sunrise_s,
        set_fn=lambda s, v: replace(s, sunrise_s=v),
    ),
    CoveLightNumberEntityDescription(
        key="sunrise_peak",
        translation_key="sunrise_peak",
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.SLIDER,
        native_min_value=1,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda s: s.sunrise_peak_pct,
        set_fn=lambda s, v: replace(s, sunrise_peak_pct=v),
    ),
    CoveLightNumberEntityDescription(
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
    CoveLightNumberEntityDescription(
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
    entry: CoveLightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the numbers."""
    async_add_entities(CoveLightNumber(entry.runtime_data, d) for d in NUMBERS)


class CoveLightNumber(CoveLightEntity, RestoreNumber):
    """A setting, restored after a restart."""

    entity_description: CoveLightNumberEntityDescription

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (
            last := await self.async_get_last_number_data()
        ) and last.native_value is not None:
            value = last.native_value
            if last.native_unit_of_measurement == UnitOfTime.MINUTES:  # until 0.7.0
                value *= 60
            coordinator = self.coordinator
            coordinator.settings = self.entity_description.set_fn(
                coordinator.settings, value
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
