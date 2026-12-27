"""Diagnostics for WLED Bedroom Cove Light."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import CoveLightConfigEntry
from .wled import WledError, probe

TO_REDACT = {"ip", "mac", "wifi"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: CoveLightConfigEntry
) -> dict[str, Any]:
    """Settings, the last sunrise, and what the light reports now."""
    coordinator = entry.runtime_data
    device: dict[str, Any]
    if (host := coordinator.host) is None:
        device = {"error": "not in the WLED integration"}
    else:
        try:
            info, cfg, problems = await probe(coordinator.client(host))
        except WledError as err:
            device = {"error": str(err)}
        else:
            device = {
                "info": async_redact_data(info, TO_REDACT),
                "realtime": cfg.get("if", {}).get("live"),
                "problems": sorted(problems),
            }
    return {
        "options": dict(entry.options),
        "settings": asdict(coordinator.settings),
        "state": asdict(coordinator.data),
        "sunrise_running": coordinator.sunrise_running,
        "last_error": coordinator.last_error,
        "device": device,
    }
