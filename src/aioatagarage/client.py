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
from collections.abc import Iterator
import contextlib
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
from .exceptions import (
    AtaAuthError,
    AtaCommandError,
    AtaCommandExpiredError,
    AtaConnectionError,
    AtaGarageError,
    AtaNotConfirmedError,
)
from .models import (
    MALFORMED,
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
from .transport import hub_ssl_context, unreachable

_LOGGER = logging.getLogger(__name__)

ASYNC_RESULT_DELAY = 1.5
"""processState 1 means accepted; the result lands in app/res/messages."""
ASYNC_RESULT_POLLS = 3
"""How often to look for that result before calling the command unconfirmed."""

COMMAND_MAX_AGE = 10.0
"""Seconds a command may wait for its turn. Later than that it isn't sent, so a
door never opens long after it was asked to."""
NEVER_EXPIRES = frozenset(
    {CMD_CLOSE, CMD_STOP, *LIGHT, *REMOTE_LOCKOUT, *PHONE_LOCKOUT}
)
"""Late but harmless, or (close, stop) better late than never. The auxiliary
output does expire: it can drive a second door or a lock."""


@contextlib.contextmanager
def _readable(what: str) -> Iterator[None]:
    """Turn a reply of the wrong shape into an AtaConnectionError."""
    try:
        yield
    except MALFORMED as err:
        raise AtaConnectionError(f"{what}: unreadable reply") from err


def _command_error(message: dict[str, Any]) -> AtaCommandError:
    try:
        body = json.loads(message.get("data") or "{}")
    except (TypeError, ValueError):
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
        except (TypeError, ValueError):
            continue
    return out


def _settled(messages: list[dict[str, Any]], device_id: str) -> bool:
    """True once the hub reports a change to this door as done.

    A refusal raises. Changes to other doors in the same queue don't count.
    shortcut: any finished message about this door counts, as no field is known
    to tie a result to its command; tighten if one turns up.
    """
    done = False
    for message in messages:
        if message.get("processState") == -1:
            raise _command_error(message)
        if message.get("processState") == 0:
            doors = parse_events([message])
            done |= not doors or any(d.device_id == device_id for d in doors)
    return done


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
        raise unreachable(host, err) from err
    except ValueError as err:
        raise AtaConnectionError(f"{host} is not a SmartDoor hub") from err
    if not isinstance(body, dict) or not body.get("bsid"):
        raise AtaConnectionError(f"{host} is not a SmartDoor hub")
    with _readable("sdk/info"):
        return parse_sdk_info(body)


class AtaHub:
    """One paired hub. Every call is serialised; safe to share between tasks.

    Only a hub showing the certificate in `credentials.hub_fingerprint` is
    accepted, unless that is empty or you pass your own `ssl_context`.
    """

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
            (ssl_context or hub_ssl_context(credentials.hub_fingerprint))
            if scheme == "https"
            else False
        )
        self._base = f"{scheme}://{host}:{port}"
        self._session_id = ""
        self._session_secret = ""
        self._session_at = 0.0
        self._lock = asyncio.Lock()
        # Door events picked up while a command waited for its own result,
        # handed to the next events() call so none are lost.
        self._pending: list[DoorStatus] = []
        # One list per command waiting for its result. Whoever reads the queue
        # hands every message to all of them.
        self._waiting: list[list[dict[str, Any]]] = []

    # ----------------------------------------------------------------- reads

    async def connect(self) -> None:
        """Open a session now, which checks the credentials."""
        async with self._lock:
            await self._login()

    async def doors(self) -> dict[str, DoorStatus]:
        """Every door these credentials can see, keyed by device ID.

        Newer than any event picked up before it, so those are dropped.
        """
        doors = await self._fetch({})
        self._pending.clear()
        return doors

    async def device_ids(self) -> tuple[str, ...]:
        """IDs of every door these credentials can see."""
        return tuple(await self.doors())

    async def status(self, device_id: str) -> DoorStatus:
        """One door's status. Matches by ID, so two-door hubs work."""
        doors = await self._fetch({"deviceId": device_id})
        return doors.get(device_id) or DoorStatus(device_id=device_id)

    async def _fetch(self, request: dict[str, Any]) -> dict[str, DoorStatus]:
        """The hub's door list. No list is an error, not a hub without doors."""
        messages = await self._call("app/res/devices/fetch", request)
        doors: dict[str, DoorStatus] | None = None
        with _readable("app/res/devices/fetch"):
            for body in _completed(messages):
                if isinstance(body, dict) and isinstance(body.get("devices"), list):
                    doors = {**(doors or {}), **parse_fetch(body)}
        if doors is None:
            raise AtaConnectionError("the hub didn't send its door list")
        return doors

    async def events(self) -> list[DoorStatus]:
        """Drain the session's change queue: one full status per change.

        Answers at once and is usually empty, so polling it every second is
        cheap. It is how wall-button and remote presses show up within a second.
        """
        await self._drain()
        found, self._pending = self._pending, []
        return found

    async def _drain(self) -> None:
        messages = await self._call("app/res/messages", None)
        self._pending.extend(parse_events(messages))
        for waiting in self._waiting:
            waiting.extend(messages)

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
                with _readable("app/res/log"):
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
        await self._change("app/res/devices/edit", device_id, {field: seconds})

    async def command(self, device_id: str, command: int) -> None:
        """Send a raw command code and wait for the hub to say it's done.

        Raises AtaCommandExpiredError if it couldn't be sent in time (never for
        close and stop), and AtaNotConfirmedError if it was sent but no result came.
        """
        await self._change(
            "app/res/action",
            device_id,
            {"action": encode_action(command)},
            deadline=None
            if command in NEVER_EXPIRES
            else time.monotonic() + COMMAND_MAX_AGE,
        )

    async def _change(
        self,
        endpoint: str,
        device_id: str,
        change: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> None:
        """Send one change to a door, once, and wait for its result."""
        messages = await self._call(
            endpoint, {"deviceId": device_id, **change}, changes=True, deadline=deadline
        )
        if _settled(messages, device_id):
            return
        results: list[dict[str, Any]] = []
        self._waiting.append(results)
        try:
            for _ in range(ASYNC_RESULT_POLLS):
                await asyncio.sleep(ASYNC_RESULT_DELAY)
                try:
                    await self._drain()
                except AtaGarageError as err:
                    raise AtaNotConfirmedError(
                        f"sent, but its result couldn't be read: {err}"
                    ) from err
                if _settled(results, device_id):
                    return
        finally:
            self._waiting = [w for w in self._waiting if w is not results]
        raise AtaNotConfirmedError("sent, but the hub gave no result")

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
            raise unreachable(self.host, err) from err
        except ValueError as err:
            raise AtaConnectionError("connect: unreadable reply") from err
        # Not a refusal (that is 401 or 403), so the credentials may still be good.
        if (
            not isinstance(reply, dict)
            or not reply.get("sessionId")
            or not reply.get("sessionSecret")
        ):
            raise AtaConnectionError("the hub gave no session")
        self._session_id = str(reply["sessionId"])
        self._session_secret = str(reply["sessionSecret"])
        self._session_at = time.monotonic()
        await self._backoff(reply.get("data"))

    @staticmethod
    async def _backoff(data: Any) -> None:
        """Wait out the hub's userAccess.nextAccess, if it asks for one."""
        try:
            if isinstance(data, str):
                data = json.loads(data)
            access = data.get("userAccess") or {}
            wait_ms = int(access.get("nextAccess") or 0) - int(time.time() * 1000)
        except MALFORMED:
            return
        if 0 < wait_ms < 30_000:
            _LOGGER.debug("hub asked for a %s ms pause", wait_ms)
            await asyncio.sleep(wait_ms / 1000 + 0.1)

    def _session_stale(self) -> bool:
        return (
            not self._session_id
            or time.monotonic() - self._session_at > SESSION_LIFETIME
        )

    async def _call(
        self,
        endpoint: str,
        request: dict[str, Any] | None,
        *,
        changes: bool = False,
        deadline: float | None = None,
    ) -> list[dict[str, Any]]:
        """POST one encrypted, signed request. Renews the session once on 403.

        A 403 means the hub did not act on it, so sending it again is safe. With
        `changes`, any other failure after sending raises AtaNotConfirmedError.
        Past `deadline` (time.monotonic) nothing is sent.
        """
        lost = AtaNotConfirmedError if changes else AtaConnectionError
        late = f"not sent: the hub wasn't ready within {COMMAND_MAX_AGE:.0f} s"
        plain = "" if request is None else json.dumps(request, separators=(",", ":"))
        creds = self.credentials
        async with self._lock:
            for _ in range(2):
                if self._session_stale():
                    await self._login()
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    raise AtaCommandExpiredError(late)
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
                        timeout=aiohttp.ClientTimeout(total=15, connect=left),
                    ) as response:
                        if response.status in (401, 403):
                            _LOGGER.debug("%s: session refused", endpoint)
                            self._session_id = ""
                            continue
                        if response.status != 200:
                            text = await response.text()
                            raise lost(
                                f"{endpoint}: HTTP {response.status} {text[:120]}"
                            )
                        reply = await response.json(content_type=None)
                    messages = json.loads(reply.get("messages") or "[]")
                except aiohttp.ConnectionTimeoutError as err:
                    if deadline is None:
                        raise AtaConnectionError(f"{endpoint}: timed out") from err
                    raise AtaCommandExpiredError(late) from err
                except TimeoutError as err:
                    raise lost(f"{endpoint}: timed out") from err
                except aiohttp.ClientConnectorError as err:
                    raise unreachable(self.host, err) from err
                except aiohttp.ClientError as err:
                    raise lost(f"{endpoint}: connection lost: {err}") from err
                except MALFORMED as err:
                    raise lost(f"{endpoint}: unreadable reply") from err
                if not isinstance(messages, list):
                    return []
                return [m for m in messages if isinstance(m, dict)]
        # The login itself worked, so the credentials are good: another client
        # with the same user, or the hub, ended the new session straight away.
        raise AtaConnectionError(f"{endpoint}: refused even with a new session")
