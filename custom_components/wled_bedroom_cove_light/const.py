"""Constants for WLED Bedroom Cove Light."""

from .picture import DEFAULT_LUX

DOMAIN = "wled_bedroom_cove_light"
WLED_DOMAIN = "wled"

CONF_WLED_ENTRY = "wled_entry"
CONF_CALIBRATION = "calibration"
CONF_LUX = ("lux_red", "lux_green", "lux_blue", "lux_white")

DEFAULT_CALIBRATION = dict(zip(CONF_LUX, DEFAULT_LUX, strict=True))

DEFAULT_SUNRISE_MINUTES = 15.0
DEFAULT_SUNRISE_PEAK_PCT = 80.0

PREVIEW_S = 60.0
PREVIEW_HOLD_S = 5.0

ISSUE_STREAM_BLOCKED = "stream_blocked"
