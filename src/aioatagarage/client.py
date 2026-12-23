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
from collections.abc import Callable, Iterator
import contextlib
from dataclasses import dataclass
from functools import partial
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
    POSITION_BASE,
    POSITION_MAX,
    POSITION_MIN,
    POSITION_STEP,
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
    AtaNotConfirmedError,
)
from .models import (
    MALFORMED,
    Activity,
    Credentials,
    DoorState,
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
"""Seconds a command may wait for its turn. After that it isn't sent."""
NEVER_EXPIRES = frozenset(
    {CMD_CLOSE, CMD_STOP, *LIGHT, *REMOTE_LOCKOUT, *PHONE_LOCKOUT}
)
"""Late but harmless, or (close, stop) better late than never. The auxiliary
output does expire: it can drive a second door or a lock."""
SESSION_MARGIN = 5.0
"""Log in again before a change if the session is this close to its end: the hub
queues results per session. Close and stop go out at once instead."""
TOGGLE_PAIRS = {
    command: pair
    for pair in (LIGHT, AUXILIARY, REMOTE_LOCKOUT, PHONE_LOCKOUT)
    for command in pair
}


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


@dataclass(eq=False)
class _Change:
    """A change the hub was asked for and hasn't answered yet."""

    device_id: str
    shows: Callable[[DoorStatus], bool]
    """Whether a door status shows what was asked for."""
    pulse: bool = False
    """What was asked for may be over at once, so an earlier status counts too."""
    sent: bool = False
    waiting: bool = True
    done: bool = False
    answered: bool = False
    """The hub's own result came, so no other can follow. A door status isn't one."""
    unclear: bool = False
    """The hub refused something, but maybe another command."""
    refused: AtaCommandError | None = None


def _shows(command: int, door: DoorStatus) -> bool:
    """Whether the door is doing, or has done, what the command asks."""
    if command == CMD_OPEN:
        return door.state in (DoorState.OPEN, DoorState.OPENING)
    if command == CMD_CLOSE:
        return door.state in (DoorState.CLOSED, DoorState.CLOSING)
    if command == CMD_STOP:
        return not door.moving and door.position >= 0
    if pair := TOGGLE_PAIRS.get(command):
        toggles = (
            door.light,
            door.auxiliary,
            door.remote_lockout,
            door.phone_lockout,
        )
        # The hub offers the command that would undo the current state.
        return any(t and t.command in pair and t.command != command for t in toggles)
    target = 5 * (command - POSITION_BASE)
    if POSITION_MIN <= target <= POSITION_MAX:
        if door.moving:
            return (door.rate > 0) == (door.position < target)
        return door.position >= 0 and abs(door.position - target) < POSITION_STEP
    # shortcut: a preset's position isn't known, so any movement counts.
    return door.moving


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
            allow_redirects=False,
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
        # Changes sent in this session without a known result, including the ones
        # given up on: their result can still turn up.
        self._changes: list[_Change] = []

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
        # A result doesn't say which command it is for, so it only counts as one
        # command's answer while no other can still get one. A door status speaks
        # for itself; the last one wins, as the queue can start with older ones.
        alone = len(self._changes) == 1
        latest: dict[str, DoorStatus] = {}
        for message in messages:
            doors = parse_events([message])
            latest.update({door.device_id: door for door in doors})
            # As text, because a door status that can't be read isn't a result either.
            is_status = "devices" in str(message.get("data"))
            if is_status and not doors:
                latest.clear()  # it may be newer than what those show
            for change in self._changes:
                if change.pulse and any(
                    d.device_id == change.device_id and change.shows(d) for d in doors
                ):
                    change.done = True
                if message.get("processState") == -1:
                    change.unclear = not alone
                    if alone and not change.answered:
                        change.answered = True
                        change.refused = _command_error(message)
                elif message.get("processState") == 0 and alone and not is_status:
                    change.done = change.answered = True
        for change in self._changes:
            if (door := latest.get(change.device_id)) and change.shows(door):
                change.done = True
        self._changes = [c for c in self._changes if not c.answered]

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
        """Send a raw command code and wait until it's done.

        That is when the hub says so, or the door's own status shows it.

        Raises AtaCommandExpiredError if it couldn't be sent in time (never for
        close and stop), and AtaNotConfirmedError if it was sent but no result came.
        """
        await self._change(
            "app/res/action",
            device_id,
            {"action": encode_action(command)},
            shows=partial(_shows, command),
            pulse=command == AUXILIARY[0],
            urgent=command in (CMD_CLOSE, CMD_STOP),
            deadline=None
            if command in NEVER_EXPIRES
            else time.monotonic() + COMMAND_MAX_AGE,
        )

    async def _change(
        self,
        endpoint: str,
        device_id: str,
        request: dict[str, Any],
        *,
        shows: Callable[[DoorStatus], bool] = lambda _: False,
        pulse: bool = False,
        urgent: bool = False,
        deadline: float | None = None,
    ) -> None:
        """Send one change to a door, once, and wait for its result."""
        change = _Change(device_id, shows, pulse)
        try:
            messages = await self._call(
                endpoint,
                {"deviceId": device_id, **request},
                change=change,
                margin=0 if urgent else SESSION_MARGIN,
                deadline=deadline,
            )
        except (AtaNotConfirmedError, asyncio.CancelledError):
            if change.sent:  # its result can still come
                change.waiting = False
                self._changes.append(change)
            raise
        for message in messages:
            if message.get("processState") == -1:
                raise _command_error(message)
        if any(message.get("processState") == 0 for message in messages):
            return
        self._changes.append(change)
        try:
            await self._result(change)
        finally:
            change.waiting = False

    async def _result(self, change: _Change) -> None:
        """Return once the change is done; raise if refused or not confirmed."""
        try:
            for _ in range(ASYNC_RESULT_POLLS):
                await asyncio.sleep(ASYNC_RESULT_DELAY)
                # Someone else may have read the result from the queue already.
                if self._settled(change):
                    return
                await self._drain()
                if self._settled(change):
                    return
            # The hub may stay silent when there was nothing to do.
            shown = change.shows(await self.status(change.device_id))
            if self._settled(change) or shown:
                return
        except (AtaAuthError, AtaConnectionError) as err:
            if self._settled(change):
                return
            raise AtaNotConfirmedError(
                f"sent, but its result couldn't be read: {err}"
            ) from err
        raise AtaNotConfirmedError("sent, but the hub gave no result")

    @staticmethod
    def _settled(change: _Change) -> bool:
        """Whether the change is done. Raises if it was refused, or may have been."""
        if change.refused:
            raise change.refused
        if change.unclear:
            raise AtaNotConfirmedError(
                "sent, but the hub refused this or another command"
            )
        return change.done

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
                allow_redirects=False,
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
        self._changes = [change for change in self._changes if change.waiting]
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

    def _session_stale(self, margin: float) -> bool:
        return (
            not self._session_id
            or time.monotonic() - self._session_at > SESSION_LIFETIME - margin
        )

    async def _call(
        self,
        endpoint: str,
        request: dict[str, Any] | None,
        *,
        change: _Change | None = None,
        margin: float = 0,
        deadline: float | None = None,
    ) -> list[dict[str, Any]]:
        """POST one encrypted, signed request. Renews the session once on 403.

        A 403 means the hub did not act on it, so sending it again is safe. With
        a `change`, any other failure after sending raises AtaNotConfirmedError.
        Past `deadline` (time.monotonic) nothing is sent. A session with less than
        `margin` seconds left is renewed first.
        """
        lost = AtaNotConfirmedError if change else AtaConnectionError
        late = f"not sent: the hub wasn't ready within {COMMAND_MAX_AGE:.0f} s"
        plain = "" if request is None else json.dumps(request, separators=(",", ":"))
        creds = self.credentials
        async with self._lock:
            for _ in range(2):
                if self._session_stale(margin):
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
                if change:
                    change.sent = True
                try:
                    async with self._http.post(
                        f"{self._base}/{endpoint}",
                        ssl=self._ssl,
                        headers=CONTROL_HEADERS,
                        json=body,
                        # A redirect could repeat a command, or leave the hub.
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(
                            total=15, connect=10 if left is None else left
                        ),
                    ) as response:
                        if response.status in (401, 403):
                            _LOGGER.debug("%s: session refused", endpoint)
                            self._session_id = ""
                            if change:
                                change.sent = False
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
