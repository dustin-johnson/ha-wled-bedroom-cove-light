"""Base entity for WLED Smooth Light."""

from typing import override

from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SmoothLightCoordinator


class SmoothLightEntity(CoordinatorEntity[SmoothLightCoordinator]):
    """An entity on the light's device."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: SmoothLightCoordinator, description: EntityDescription
    ) -> None:
        """Attach the entity to the device."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.mac}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    @override
    def available(self) -> bool:
        """Always, so that a sunrise that can't reach the light fails with an error."""
        return True
