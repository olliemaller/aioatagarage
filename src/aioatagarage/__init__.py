"""Async local-network client for ATA (Automatic Technology) smart garage hubs.

Works with the SmartDoorDevices hub built into the ATA Syncro and other smart
openers, and the same hub used by B&D. Local after a one-time pairing.
"""

from __future__ import annotations

from .client import AtaHub, fetch_sdk_info
from .const import CONTROL_PORT, DISCOVERY_PORT, PARAMETER_FIELDS, SDK_PORT
from .discovery import DiscoveredHub, discover, find
from .exceptions import (
    AtaAuthError,
    AtaCommandError,
    AtaConnectionError,
    AtaGarageError,
    AtaPairingError,
)
from .models import (
    Activity,
    Credentials,
    DoorState,
    DoorStatus,
    HubInfo,
    Preset,
    SdkInfo,
    Toggle,
)
from .pairing import pair
from .transport import hub_ssl_context, read_hub_id

__version__ = "0.1.0"

__all__ = [
    "CONTROL_PORT",
    "DISCOVERY_PORT",
    "PARAMETER_FIELDS",
    "SDK_PORT",
    "Activity",
    "AtaAuthError",
    "AtaCommandError",
    "AtaConnectionError",
    "AtaGarageError",
    "AtaHub",
    "AtaPairingError",
    "Credentials",
    "DiscoveredHub",
    "DoorState",
    "DoorStatus",
    "HubInfo",
    "Preset",
    "SdkInfo",
    "Toggle",
    "__version__",
    "discover",
    "fetch_sdk_info",
    "find",
    "hub_ssl_context",
    "pair",
    "read_hub_id",
]
