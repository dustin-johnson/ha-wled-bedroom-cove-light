"""One light for a WLED RGBW strip: smooth warm white fades and sunrises, streamed over UDP."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import ISSUES, CoveLightConfigEntry, CoveLightCoordinator, issue_id
from .services import async_setup_services

SETTINGS = (Platform.NUMBER,)
PLATFORMS = (Platform.BUTTON, Platform.LIGHT, Platform.SENSOR, Platform.SWITCH)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: CoveLightConfigEntry) -> None:
    """Check the light, then add its device."""
    coordinator = CoveLightCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_follow()
    entry.runtime_data = coordinator
    forward = hass.config_entries.async_forward_entry_setups
    await forward(entry, SETTINGS)  # restored before anything can turn the light on
    await forward(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: CoveLightConfigEntry) -> None:
    """Unload; whatever is being drawn is cancelled with the entry, which leaves the light in order."""
    platforms = (*SETTINGS, *PLATFORMS)
    await hass.config_entries.async_unload_platforms_or_raise(entry, platforms)


async def async_remove_entry(hass: HomeAssistant, entry: CoveLightConfigEntry) -> None:
    """Delete the entry's repair issues."""
    for key in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, issue_id(key, entry))
