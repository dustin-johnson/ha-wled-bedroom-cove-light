"""One light for a WLED RGBW strip: smooth warm white fades and sunrises, streamed over DDP."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import (
    ISSUES,
    SmoothLightConfigEntry,
    SmoothLightCoordinator,
    issue_id,
)
from .services import async_setup_services

PLATFORMS = (
    Platform.BUTTON,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SmoothLightConfigEntry) -> None:
    """Check the light, then add its device."""
    coordinator = SmoothLightCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_follow()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(
    hass: HomeAssistant, entry: SmoothLightConfigEntry
) -> None:
    """Unload; whatever is being drawn is cancelled with the entry, which leaves the light in order."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: SmoothLightConfigEntry
) -> None:
    """Delete the entry's repair issues."""
    for key in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, issue_id(key, entry))
