"""Data types, and turning hub payloads into them."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
import json
import math
from typing import Any

from .const import (
    AUXILIARY,
    HIDDEN_LOG_TYPES,
    LIGHT,
    PHONE_LOCKOUT,
    POSITION_BASE,
    POSITION_MAX,
    POSITION_MIN,
    POSITION_STEP,
    REMOTE_LOCKOUT,
)

MALFORMED = (AttributeError, KeyError, TypeError, ValueError, OverflowError)
"""What the parsers here raise for a reply that isn't shaped as expected."""


@dataclass(frozen=True, kw_only=True)
class Credentials:
    """What pairing produces. Store it; it never needs the cloud again.

    `control_secret` is the secret the cloud issued. The hub signs runtime
    control with that value only, never with the SDK secret pairing derives.
    """

    hub_id: str
    phone_id: str
    phone_password: str
    control_secret: str
    user_password: str
    devices: tuple[str, ...] = ()
    rsa_key_der_b64: str = ""
    sdk_phone_password: str = ""
    sdk_secret: str = ""
    user_id: str = ""
    hub_fingerprint: str = ""
    """SHA-256 of the hub's certificate. Empty means unchecked."""

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe form for storage."""
        data = asdict(self)
        data["devices"] = list(self.devices)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Credentials:
        """Reverse of as_dict. Unknown keys are ignored."""
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        known["devices"] = tuple(known.get("devices") or ())
        return cls(**known)


class DoorState(StrEnum):
    """Door state from position and travel rate."""

    OPEN = "open"
    CLOSED = "closed"
    OPENING = "opening"
    CLOSING = "closing"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


@dataclass(frozen=True, kw_only=True)
class Preset:
    """A partial-open preset named in the app (for example Pet or Parcel)."""

    command: int
    label: str


@dataclass(frozen=True, kw_only=True)
class Toggle:
    """A two-state feature such as the light or a lockout.

    The hub only lists the command that would flip it, so if it offers
    "off" the feature is on.
    """

    command: int
    is_on: bool
    label: str = ""


@dataclass(frozen=True, kw_only=True)
class Activity:
    """One entry from the hub's activity log, already worded by the hub."""

    text: str
    log_id: int
    time_ms: int
    """Unix milliseconds by the hub's clock."""
    source: int = 0
    alert: int = 0
    log_type: int | None = None

    @property
    def is_alert(self) -> bool:
        """The hub flagged this entry as an alert (beam, fault, battery...)."""
        return self.alert != 0


@dataclass(frozen=True, kw_only=True)
class HubInfo:
    """From app/res/base/info."""

    name: str = ""
    serial_number: str = ""
    version: str = ""
    firmware: str = ""
    ip_address: str = ""
    mac_address: str = ""
    wifi_signal: str = ""


@dataclass(frozen=True, kw_only=True)
class SdkInfo:
    """From the unauthenticated SDK `sdk/info` call."""

    hub_id: str
    name: str = ""
    version: int = 0
    clock_ms: int = 0
    mono: int = 0


@dataclass(frozen=True, kw_only=True)
class DoorStatus:
    """One opener at one moment."""

    device_id: str
    name: str = ""
    position: int = -1
    """0 closed, 100 open, -1 unknown."""
    rate: float = 0.0
    """Percent per second: above 0 opening, below 0 closing."""
    percent_supported: bool = True
    presets: tuple[Preset, ...] = ()
    light: Toggle | None = None
    auxiliary: Toggle | None = None
    remote_lockout: Toggle | None = None
    phone_lockout: Toggle | None = None
    status_messages: tuple[str, ...] = ()
    """Whatever the hub puts in `status` (warnings shown on the app's door tile)."""
    activity: Activity | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def state(self) -> DoorState:
        """Coarse door state."""
        if self.rate > 0:
            return DoorState.OPENING
        if self.rate < 0:
            return DoorState.CLOSING
        if self.position < 0:
            return DoorState.UNKNOWN
        if self.position == 0:
            return DoorState.CLOSED
        if self.position >= 100:
            return DoorState.OPEN
        return DoorState.PARTIAL

    @property
    def moving(self) -> bool:
        """True while the door travels."""
        return self.rate != 0


def position_command(percent: int) -> int:
    """Command code for an exact position: 5 to 95 in steps of 5."""
    if percent % POSITION_STEP or not POSITION_MIN <= percent <= POSITION_MAX:
        raise ValueError(
            f"position must be {POSITION_MIN}-{POSITION_MAX} in steps of "
            f"{POSITION_STEP}, not {percent}"
        )
    return POSITION_BASE + percent // POSITION_STEP


def encode_action(command: int) -> dict[str, int]:
    """The `action` object for app/res/action."""
    return {"base": command - 256} if command >= 256 else {"cmd": command}


def decode_action(action: dict[str, Any]) -> int | None:
    """Command code from an `action` object, whichever form it takes."""
    if "cmd" in action:
        return int(action["cmd"])
    if "base" in action:
        return int(action["base"]) + 256
    return None


def parse_activity(raw: dict[str, Any] | None) -> Activity | None:
    """One log entry."""
    if not raw:
        return None
    log_type = raw.get("logType")
    return Activity(
        text=str(raw.get("text", "")),
        log_id=int(raw.get("logId") or 0),
        time_ms=int(raw.get("time") or 0),
        source=int(raw.get("source") or 0),
        alert=int(raw.get("alert") or 0),
        log_type=None if log_type is None else int(log_type),
    )


def parse_log(entries: list[dict[str, Any]]) -> list[Activity]:
    """The full log, without the entry types the app hides."""
    out: list[Activity] = []
    for raw in entries:
        if raw.get("logType") in HIDDEN_LOG_TYPES:
            continue
        if (entry := parse_activity(raw)) is not None:
            out.append(entry)
    return out


def _status_texts(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    texts: list[str] = []
    for item in raw:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict):
            text = item.get("text") or item.get("title") or item.get("message")
            texts.append(str(text) if text else json.dumps(item, sort_keys=True))
        elif item is not None:
            texts.append(str(item))
    return tuple(texts)


def device_id_of(entry: dict[str, Any]) -> str | None:
    """Device ID from a devices/fetch element."""
    device = entry.get("device") or {}
    found = entry.get("deviceId") or device.get("deviceId") or device.get("id")
    return str(found) if found else None


def parse_door(device_id: str, entry: dict[str, Any]) -> DoorStatus:
    """One element of devices/fetch's `devices` list."""
    device = entry.get("device") or {}
    position = device.get("position")
    rate = float(device.get("rate") or 0)
    if not math.isfinite(rate):
        raise ValueError(f"rate is {rate}")
    presets: list[Preset] = []
    toggles: dict[str, Toggle] = {}
    pairs = {
        "light": LIGHT,
        "auxiliary": AUXILIARY,
        "remote_lockout": REMOTE_LOCKOUT,
        "phone_lockout": PHONE_LOCKOUT,
    }
    for aux in entry.get("aux") or []:
        command = decode_action(aux.get("action") or {})
        if command is None:
            continue
        label = str(aux.get("title", ""))
        for name, pair in pairs.items():
            if command in pair:
                toggles[name] = Toggle(
                    command=command, is_on=command == pair[1], label=label
                )
                break
        else:
            presets.append(Preset(command=command, label=label))
    supported = device.get(
        "openPercentageSupported", entry.get("openPercentageSupported")
    )
    return DoorStatus(
        device_id=device_id,
        name=str(entry.get("name", "")),
        position=-1 if position is None else int(position),
        rate=rate,
        percent_supported=True if supported is None else bool(supported),
        presets=tuple(presets),
        status_messages=_status_texts(entry.get("status")),
        activity=parse_activity(entry.get("log")),
        raw=entry,
        **toggles,
    )


def parse_fetch(body: dict[str, Any]) -> dict[str, DoorStatus]:
    """Every door in a devices/fetch document, keyed by device ID.

    The hub returns all doors even when asked for one, so callers pick theirs
    by ID (taking the first entry is wrong on two-door hubs). Raises one of
    MALFORMED if a door can't be read or told apart.
    """
    order = body.get("deviceOrder")
    if order is None:
        order = []
    elif not isinstance(order, list):
        raise TypeError("deviceOrder is not a list")
    doors: dict[str, DoorStatus] = {}
    entries = body.get("devices") or []
    for index, entry in enumerate(entries):
        listed = order[index] if index < len(order) else None
        if not isinstance(entry, dict):
            if listed:
                raise TypeError(f"door {listed} is not an object")
            continue  # an empty slot
        device_id = device_id_of(entry) or (str(listed) if listed else None)
        if not device_id:
            raise ValueError(f"door {index} has no ID")
        doors[device_id] = parse_door(device_id, entry)
    if entries and not order and not doors:
        raise ValueError("no door can be read")
    return doors


def parse_events(messages: list[dict[str, Any]]) -> list[DoorStatus]:
    """app/res/messages: the hub queues one full status per change."""
    out: list[DoorStatus] = []
    for message in messages:
        if message.get("processState") == -1:
            continue
        try:
            out.extend(parse_fetch(json.loads(message.get("data") or "")).values())
        except MALFORMED:
            continue
    return out


def parse_hub_info(data: dict[str, Any]) -> HubInfo:
    """app/res/base/info answers with human-readable keys."""
    ap_name = str(data.get("AP Name", ""))
    return HubInfo(
        name=str(data.get("Hub Name", "")),
        serial_number=ap_name[3:] if ap_name.upper().startswith("ATA") else ap_name,
        version=str(data.get("Hub Version", "")),
        firmware=str(data.get("Hub Firmware", "")).strip(),
        ip_address=str(data.get("IP Address", "")),
        mac_address=str(data.get("MAC Address", "")),
        wifi_signal=str(data.get("Wi-Fi Signal", "")),
    )


def parse_sdk_info(data: dict[str, Any]) -> SdkInfo:
    """sdk/info: {"bsid","mono","clock","name","version"}."""
    return SdkInfo(
        hub_id=str(data.get("bsid", "")),
        name=str(data.get("name", "")),
        version=int(data.get("version") or 0),
        clock_ms=int(data.get("clock") or 0),
        mono=int(data.get("mono") or 0),
    )
