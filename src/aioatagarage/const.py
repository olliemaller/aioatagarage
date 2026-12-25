"""Values fixed by the hub's firmware. None of them are design choices."""

from __future__ import annotations

from typing import Final

CONTROL_PORT: Final = 8989
"""Session-based control API: status, door, light and lockout commands."""

SDK_PORT: Final = 8991
"""The newer SDK API. `sdk/info` needs no login; the rest is used in pairing."""

DISCOVERY_PORT: Final = 8453
"""UDP: the app broadcasts {"base":1} here and hubs answer with JSON."""

CLOUD_URL: Final = "https://ata.smartdoordevices.com"
"""ATA's cloud. Contacted once, to redeem the app's activation code.

The other brands' servers (version2, version3) refuse codes from the ATA app.
"""

CLOUD_HEADERS: Final = {
    "User-Agent": "sddAndroid-2.21.1-python-client(35)",
    "version": "2.21.1",
    "app-version": "2.21.1",
    "platform": "android",
}

DEFAULT_CLIENT_NAME: Final = "HomeAssistant"
"""How a paired client shows in the app's list of phones and in the log."""

CONTROL_HEADERS: Final = {
    "Content-Type": "application/json",
    "version": "2.21.1",
    "app-version": "1.2.3",
}
SDK_HEADERS: Final = {
    "Content-Type": "application/json",
    "sdk": "3.7.0",
    "platform": "android",
}

SESSION_LIFETIME: Final = 110.0
"""Seconds. The hub drops a control session after about 120 s."""

# Command codes for app/res/action.
CMD_OPEN: Final = 2
CMD_STOP: Final = 3
CMD_CLOSE: Final = 4
PRESET_COMMANDS: Final = (5, 6, 7)
"""The three partial-open presets the app lets you name (pet, parcel, ...)."""
LIGHT: Final = (16, 17)
AUXILIARY: Final = (18, 19)
REMOTE_LOCKOUT: Final = (20, 21)
PHONE_LOCKOUT: Final = (258, 257)
"""Each toggle pair is (turn on, turn off). Codes of 256 and up travel as
{"base": code - 256} instead of {"cmd": code}."""

POSITION_MIN: Final = 5
POSITION_MAX: Final = 95
POSITION_STEP: Final = 5
POSITION_BASE: Final = 31
"""Exact position command = POSITION_BASE + percent // POSITION_STEP."""

# Advanced parameters for app/res/devices/edit, in seconds.
PARAMETER_FIELDS: Final = {
    "light_time": "parameterLightTime",
    "auto_close_time": "parameterAutoCloseTime",
    "pe_auto_close_time": "parameterPEAutoCloseTime",
    "aux_output_time": "parameterAuxOutputTime",
}

HIDDEN_LOG_TYPES: Final = frozenset({0, 21})
"""Log types the vendor app hides as noise."""
