"""How far a sunrise is, and how the last one ended."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .coordinator import SmoothLightConfigEntry, SmoothLightData
from .entity import SmoothLightEntity
from .player import Outcome

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SmoothLightSensorEntityDescription(SensorEntityDescription):
    """A sensor that reads the coordinator's state."""

    value_fn: Callable[[SmoothLightData], StateType]


SENSORS = (
    SmoothLightSensorEntityDescription(
        key="sunrise_progress",
        translation_key="sunrise_progress",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=lambda d: (
            None if d.sunrise_progress is None else round(d.sunrise_progress * 100, 1)
        ),
    ),
    SmoothLightSensorEntityDescription(
        key="last_sunrise",
        translation_key="last_sunrise",
        device_class=SensorDeviceClass.ENUM,
        options=list(Outcome),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.last_sunrise,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmoothLightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors."""
    async_add_entities(SmoothLightSensor(entry.runtime_data, d) for d in SENSORS)


class SmoothLightSensor(SmoothLightEntity, SensorEntity):
    """A sensor that reads the coordinator's state."""

    entity_description: SmoothLightSensorEntityDescription

    @property
    @override
    def native_value(self) -> StateType:
        return self.entity_description.value_fn(self.coordinator.data)
