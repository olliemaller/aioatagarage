"""Runtime client for a paired hub. LAN only: the cloud is never used here.

Each call runs inside an `app/connect` session (sessionId and sessionSecret,
about two minutes long). The request JSON is AES-encrypted with the control
secret, seeded by the millisecond timestamp, and signed twice with HMAC: once
with the session secret and once with the control secret.

The hub allows one session per paired phone. A second client using the same
credentials makes both fail, so share one AtaHub per pairing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from typing import Any

import aiohttp

from .const import (
    AUXILIARY,
    CMD_CLOSE,
    CMD_OPEN,
    CMD_STOP,
    CONTROL_HEADERS,
    CONTROL_PORT,
    LIGHT,
    PARAMETER_FIELDS,
    PHONE_LOCKOUT,
    REMOTE_LOCKOUT,
    SDK_HEADERS,
    SDK_PORT,
    SESSION_LIFETIME,
)
from .crypto import control_encrypt, hmac_b64
from .exceptions import AtaAuthError, AtaCommandError, AtaConnectionError
from .models import (
    Activity,
    Credentials,
    DoorStatus,
    HubInfo,
    SdkInfo,
    encode_action,
    parse_events,
    parse_fetch,
    parse_hub_info,
    parse_log,
    parse_sdk_info,
    position_command,
)
from .transport import hub_ssl_context

_LOGGER = logging.getLogger(__name__)

ASYNC_RESULT_DELAY = 1.5
"""processState 1 means accepted; the result lands in app/res/messages."""


def _command_error(message: dict[str, Any]) -> AtaCommandError:
    try:
        body = json.loads(message.get("data") or "{}")
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return AtaCommandError(
        body.get("code", "?"), str(body.get("description", "unknown error"))
    )


def _completed(messages: list[dict[str, Any]]) -> list[Any]:
    """The decoded `data` of every message with processState 0."""
    out: list[Any] = []
    for message in messages:
        if message.get("processState") != 0:
            continue
        try:
            out.append(json.loads(message.get("data") or "{}"))
        except ValueError:
            continue
    return out


async def fetch_sdk_info(
    session: aiohttp.ClientSession,
    host: str,
    *,
    ssl_context: ssl.SSLContext | None = None,
    port: int = SDK_PORT,
    scheme: str = "https",
    timeout: float = 10,
) -> SdkInfo:
    """Ask a hub who it is. Needs no pairing (POST sdk/info)."""
    try:
        async with session.post(
            f"{scheme}://{host}:{port}/sdk/info",
            ssl=(ssl_context or hub_ssl_context()) if scheme == "https" else False,
            headers=SDK_HEADERS,
            data="{}",
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            if response.status != 200:
                raise AtaConnectionError(f"sdk/info answered HTTP {response.status}")
            body = await response.json(content_type=None)
    except TimeoutError as err:
        raise AtaConnectionError(f"timed out asking {host} for sdk/info") from err
    except aiohttp.ClientError as err:
        raise AtaConnectionError(f"cannot reach {host}: {err}") from err
    if not isinstance(body, dict) or not body.get("bsid"):
        raise AtaConnectionError(f"{host} is not a SmartDoor hub")
    return parse_sdk_info(body)


class AtaHub:
    """One paired hub. Every call is serialised; safe to share between tasks."""

    def __init__(
        self,
        host: str,
        credentials: Credentials,
        session: aiohttp.ClientSession,
        *,
        ssl_context: ssl.SSLContext | None = None,
        port: int = CONTROL_PORT,
        scheme: str = "https",
    ) -> None:
        self.host = host
        self.credentials = credentials
        self._http = session
        self._ssl: ssl.SSLContext | bool = (
            (ssl_context or hub_ssl_context()) if scheme == "https" else False
        )
        self._base = f"{scheme}://{host}:{port}"
        self._session_id = ""
        self._session_secret = ""
        self._session_at = 0.0
        self._lock = asyncio.Lock()
        # Door events picked up while a command waited for its own result,
        # handed to the next events() call so none are lost.
        self._pending: list[DoorStatus] = []

    # ----------------------------------------------------------------- reads

    async def connect(self) -> None:
        """Open a session now, which checks the credentials."""
        async with self._lock:
            await self._login()

    async def doors(self) -> dict[str, DoorStatus]:
        """Every door these credentials can see, keyed by device ID."""
        doors: dict[str, DoorStatus] = {}
        for body in _completed(await self._call("app/res/devices/fetch", {})):
            if isinstance(body, dict):
                doors.update(parse_fetch(body))
        return doors

    async def device_ids(self) -> tuple[str, ...]:
        """IDs of every door these credentials can see."""
        return tuple(await self.doors())

    async def status(self, device_id: str) -> DoorStatus:
        """One door's status. Matches by ID, so two-door hubs work."""
        for body in _completed(
            await self._call("app/res/devices/fetch", {"deviceId": device_id})
        ):
            if isinstance(body, dict) and (door := parse_fetch(body).get(device_id)):
                return door
        return DoorStatus(device_id=device_id)

    async def events(self) -> list[DoorStatus]:
        """Drain the session's change queue: one full status per change.

        Answers at once and is usually empty, so polling it every second is
        cheap. It is how wall-button and remote presses show up within a second.
        """
        fresh = parse_events(await self._call("app/res/messages", None))
        found, self._pending = [*self._pending, *fresh], []
        return found

    async def hub_info(self) -> HubInfo | None:
        """Name, firmware, MAC address and Wi-Fi signal."""
        for body in _completed(await self._call("app/res/base/info", {})):
            if isinstance(body, dict):
                return parse_hub_info(body)
        return None

    async def log(self, device_id: str) -> list[Activity]:
        """The door's activity log, newest first as the hub sends it."""
        for body in _completed(
            await self._call("app/res/log", {"deviceId": device_id})
        ):
            if isinstance(body, dict):
                return parse_log(body.get("logs") or [])
        return []

    # -------------------------------------------------------------- commands

    async def open(self, device_id: str) -> None:
        """Open fully."""
        await self.command(device_id, CMD_OPEN)

    async def close(self, device_id: str) -> None:
        """Close fully."""
        await self.command(device_id, CMD_CLOSE)

    async def stop(self, device_id: str) -> None:
        """Stop where it is."""
        await self.command(device_id, CMD_STOP)

    async def set_position(self, device_id: str, percent: int) -> None:
        """Go to an exact position. 0 and 100 mean close and open."""
        if percent <= 0:
            await self.close(device_id)
        elif percent >= 100:
            await self.open(device_id)
        else:
            await self.command(device_id, position_command(percent))

    async def set_light(self, device_id: str, on: bool) -> None:
        """Opener light on or off."""
        await self.command(device_id, LIGHT[0] if on else LIGHT[1])

    async def set_auxiliary(self, device_id: str, on: bool) -> None:
        """Auxiliary output on or off."""
        await self.command(device_id, AUXILIARY[0] if on else AUXILIARY[1])

    async def set_remote_lockout(self, device_id: str, on: bool) -> None:
        """Ignore handheld remotes while on."""
        await self.command(device_id, REMOTE_LOCKOUT[0] if on else REMOTE_LOCKOUT[1])

    async def set_phone_lockout(self, device_id: str, on: bool) -> None:
        """Ignore app commands while on. Status reads still work."""
        await self.command(device_id, PHONE_LOCKOUT[0] if on else PHONE_LOCKOUT[1])

    async def set_parameter(self, device_id: str, name: str, seconds: int) -> None:
        """Set light_time, auto_close_time, pe_auto_close_time or aux_output_time."""
        try:
            field = PARAMETER_FIELDS[name]
        except KeyError:
            raise ValueError(f"unknown parameter {name!r}") from None
        if not 0 <= seconds <= 65535:
            raise ValueError("seconds must be 0-65535")
        for message in await self._call(
            "app/res/devices/edit", {"deviceId": device_id, field: seconds}
        ):
            if message.get("processState") == -1:
                raise _command_error(message)

    async def command(self, device_id: str, command: int) -> None:
        """Send a raw command code and wait for the hub to accept it."""
        messages = await self._call(
            "app/res/action", {"deviceId": device_id, "action": encode_action(command)}
        )
        for message in messages:
            state = message.get("processState", -1)
            if state == -1:
                raise _command_error(message)
            if state == 1:
                await asyncio.sleep(ASYNC_RESULT_DELAY)
                later = await self._call("app/res/messages", None)
                self._pending.extend(parse_events(later))
                for result in later:
                    if result.get("processState") == -1:
                        raise _command_error(result)
                return

    # ------------------------------------------------------------- transport

    async def _login(self) -> None:
        creds = self.credentials
        try:
            async with self._http.post(
                f"{self._base}/app/connect",
                ssl=self._ssl,
                json={
                    "bsid": creds.hub_id,
                    "phoneId": creds.phone_id,
                    "phonePassword": creds.phone_password,
                    "userPassword": creds.user_password,
                    "communicationType": 1,
                },
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status in (401, 403):
                    raise AtaAuthError("the hub refused the stored credentials")
                if response.status != 200:
                    text = await response.text()
                    raise AtaConnectionError(
                        f"connect: HTTP {response.status} {text[:120]}"
                    )
                reply = await response.json(content_type=None)
        except TimeoutError as err:
            raise AtaConnectionError(f"timed out connecting to {self.host}") from err
        except aiohttp.ClientError as err:
            raise AtaConnectionError(f"cannot reach {self.host}: {err}") from err
        if not isinstance(reply, dict):
            raise AtaAuthError("the hub gave no session")
        try:
            self._session_id = str(reply["sessionId"])
            self._session_secret = str(reply["sessionSecret"])
        except KeyError as err:
            raise AtaAuthError("the hub gave no session") from err
        self._session_at = time.monotonic()
        await self._backoff(reply.get("data"))

    @staticmethod
    async def _backoff(data: Any) -> None:
        """Wait out the hub's userAccess.nextAccess, if it asks for one."""
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                return
        if not isinstance(data, dict):
            return
        access = data.get("userAccess") or {}
        wait_ms = int(access.get("nextAccess") or 0) - int(time.time() * 1000)
        if 0 < wait_ms < 30_000:
            _LOGGER.debug("hub asked for a %s ms pause", wait_ms)
            await asyncio.sleep(wait_ms / 1000 + 0.1)

    def _session_stale(self) -> bool:
        return (
            not self._session_id
            or time.monotonic() - self._session_at > SESSION_LIFETIME
        )

    async def _call(
        self, endpoint: str, request: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        """POST one encrypted, signed request. Renews the session once on 403."""
        plain = "" if request is None else json.dumps(request, separators=(",", ":"))
        creds = self.credentials
        async with self._lock:
            for attempt in range(2):
                if self._session_stale():
                    await self._login()
                stamp = int(time.time() * 1000)
                data = control_encrypt(creds.control_secret, str(stamp), plain)
                signed = f"{stamp}:{data}"
                body = {
                    "bsid": creds.hub_id,
                    "sessionId": self._session_id,
                    "time": stamp,
                    "data": data,
                    "processId": "0",
                    "sessionSig": hmac_b64(self._session_secret, signed),
                    "phoneSig": hmac_b64(creds.control_secret, signed),
                    "isEncrypted": True,
                }
                try:
                    async with self._http.post(
                        f"{self._base}/{endpoint}",
                        ssl=self._ssl,
                        headers=CONTROL_HEADERS,
                        json=body,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as response:
                        if response.status == 403 and attempt == 0:
                            _LOGGER.debug(
                                "%s: session refused, logging in again", endpoint
                            )
                            self._session_id = ""
                            continue
                        if response.status in (401, 403):
                            raise AtaAuthError(
                                f"{endpoint}: the hub refused the session"
                            )
                        if response.status != 200:
                            text = await response.text()
                            raise AtaConnectionError(
                                f"{endpoint}: HTTP {response.status} {text[:120]}"
                            )
                        reply = await response.json(content_type=None)
                except TimeoutError as err:
                    raise AtaConnectionError(f"{endpoint}: timed out") from err
                except aiohttp.ClientError as err:
                    raise AtaConnectionError(
                        f"cannot reach {self.host}: {err}"
                    ) from err
                try:
                    messages = json.loads(reply.get("messages") or "[]")
                except (AttributeError, TypeError, ValueError) as err:
                    raise AtaConnectionError(f"{endpoint}: unreadable reply") from err
                return messages if isinstance(messages, list) else []
        raise AtaAuthError(f"{endpoint}: refused even with a new session")
