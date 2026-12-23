from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import aiohttp
import pytest

from aioatagarage import (
    AtaAuthError,
    AtaCommandError,
    AtaCommandExpiredError,
    AtaConnectionError,
    AtaHub,
    AtaNotConfirmedError,
    Credentials,
    DoorState,
)
from aioatagarage import client as client_module

from .fake_hub import DOOR_A, DOOR_B, FakeHub, door


async def test_doors_matched_by_id(hub: AtaHub) -> None:
    doors = await hub.doors()
    assert set(doors) == {DOOR_A, DOOR_B}
    right = await hub.status(DOOR_B)
    assert right.name == "Right"
    assert right.state is DoorState.OPEN
    left = await hub.status(DOOR_A)
    assert left.state is DoorState.CLOSED
    assert left.light is not None
    assert left.light.is_on is False
    assert left.remote_lockout is not None
    assert left.remote_lockout.is_on is True
    assert left.phone_lockout is not None
    assert left.phone_lockout.is_on is False
    assert [p.label for p in left.presets] == ["Pet"]
    assert left.activity is not None
    assert left.activity.text == "Closed by Remote"
    assert await hub.device_ids() == (DOOR_A, DOOR_B)


async def test_unknown_door(hub: AtaHub) -> None:
    status = await hub.status("nope")
    assert status.state is DoorState.UNKNOWN


async def test_one_session_reused(hub: AtaHub, fake: FakeHub) -> None:
    await hub.doors()
    await hub.doors()
    assert fake.sessions == 1


async def test_renews_on_403(hub: AtaHub, fake: FakeHub) -> None:
    await hub.connect()
    fake.refuse_next = 1
    await hub.doors()
    assert fake.sessions == 2


async def test_refused_twice_is_temporary(hub: AtaHub, fake: FakeHub) -> None:
    fake.refuse_next = 2
    with pytest.raises(AtaConnectionError, match="new session"):
        await hub.doors()
    assert await hub.doors()


@pytest.mark.parametrize("reply", [{}, [], {"sessionId": None, "sessionSecret": "x"}])
async def test_no_session_is_temporary(hub: AtaHub, fake: FakeHub, reply: Any) -> None:
    fake.session_reply = reply
    with pytest.raises(AtaConnectionError, match="no session"):
        await hub.connect()


@pytest.mark.parametrize("data", ["x", [1], {"userAccess": [1]}])
async def test_malformed_backoff_ignored(hub: AtaHub, fake: FakeHub, data: Any) -> None:
    fake.session_reply = {"sessionId": "s", "sessionSecret": "sess", "data": data}
    await hub.connect()


async def test_bad_credentials(fake: FakeHub, hub: AtaHub, creds: Credentials) -> None:
    hub.credentials = Credentials(**{**creds.as_dict(), "phone_password": "wrong"})
    with pytest.raises(AtaAuthError):
        await hub.connect()


async def test_commands(hub: AtaHub, fake: FakeHub) -> None:
    await hub.open(DOOR_A)
    await hub.close(DOOR_A)
    await hub.stop(DOOR_A)
    await hub.set_position(DOOR_A, 50)
    await hub.set_position(DOOR_A, 0)
    await hub.set_position(DOOR_A, 100)
    await hub.set_light(DOOR_A, True)
    await hub.set_auxiliary(DOOR_A, False)
    await hub.set_remote_lockout(DOOR_A, True)
    await hub.set_phone_lockout(DOOR_A, True)
    actions = [r["action"] for p, r in fake.requests if p == "app/res/action"]
    assert actions == [
        {"cmd": 2},
        {"cmd": 4},
        {"cmd": 3},
        {"cmd": 41},
        {"cmd": 4},
        {"cmd": 2},
        {"cmd": 16},
        {"cmd": 19},
        {"cmd": 20},
        {"base": 2},
    ]


async def test_command_error(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_error = {"code": 5, "description": "Door is locked"}
    with pytest.raises(AtaCommandError, match="locked"):
        await hub.open(DOOR_A)


async def test_async_command_collects_events(
    hub: AtaHub, fake: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "ASYNC_RESULT_DELAY", 0)
    fake.action_state = 1
    moving = door(DOOR_A, "Left", 20, device={"position": 20, "rate": 10})
    fake.queue = [fake.done({"devices": [moving]})]
    await hub.open(DOOR_A)
    events = await hub.events()
    assert [e.state for e in events] == [DoorState.OPENING]
    assert await hub.events() == []


async def test_set_parameter(hub: AtaHub, fake: FakeHub) -> None:
    await hub.set_parameter(DOOR_A, "auto_close_time", 60)
    assert fake.requests[-1] == (
        "app/res/devices/edit",
        {"deviceId": DOOR_A, "parameterAutoCloseTime": 60},
    )
    with pytest.raises(ValueError, match="unknown"):
        await hub.set_parameter(DOOR_A, "nope", 1)
    with pytest.raises(ValueError, match="0-65535"):
        await hub.set_parameter(DOOR_A, "light_time", -1)
    fake.action_error = {"code": 1, "description": "no"}
    with pytest.raises(AtaCommandError):
        await hub.set_parameter(DOOR_A, "light_time", 5)


async def test_hub_info_and_log(hub: AtaHub) -> None:
    info = await hub.hub_info()
    assert info is not None
    assert info.serial_number == "51001C00"
    assert info.firmware == "FW101-123"
    log = await hub.log(DOOR_A)
    assert [e.text for e in log] == ["Opened"]


def test_command_error_parsing() -> None:
    err = client_module._command_error({"data": "not json"})
    assert "unknown" in str(err)
    err = client_module._command_error({"data": json.dumps([1])})
    assert "unknown" in str(err)


FETCH = "app/res/devices/fetch"
ACTION = "app/res/action"
MESSAGES = "app/res/messages"


@pytest.fixture
def no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "ASYNC_RESULT_DELAY", 0)


def opens(fake: FakeHub) -> int:
    return fake.raw.count(ACTION)


@pytest.mark.usefixtures("no_delay")
async def test_empty_reply_is_not_success(hub: AtaHub, fake: FakeHub) -> None:
    fake.replies[ACTION] = json.dumps({"messages": "[]"})
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    assert opens(fake) == 1


@pytest.mark.usefixtures("no_delay")
async def test_pending_without_result(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_state = 1
    # Another door's change is no answer to this command.
    fake.queue = [fake.done({"devices": [door(DOOR_B, "Right", 50)]})]
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    assert opens(fake) == 1
    assert [e.device_id for e in await hub.events()] == [DOOR_B]


@pytest.mark.usefixtures("no_delay")
async def test_parameter_waits_for_its_result(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_state = 1
    fake.queue = [fake.done({"code": 5, "description": "Not allowed"}, -1)]
    with pytest.raises(AtaCommandError, match="Not allowed"):
        await hub.set_parameter(DOOR_A, "auto_close_time", 60)
    fake.queue = [fake.done({})]
    await hub.set_parameter(DOOR_A, "auto_close_time", 60)


async def test_result_read_by_events_reaches_the_command(
    hub: AtaHub, fake: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "ASYNC_RESULT_DELAY", 0.1)
    fake.action_state = 1
    command = asyncio.create_task(hub.open(DOOR_A))
    async with asyncio.timeout(1):
        while not opens(fake):  # noqa: ASYNC110
            await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    fake.queue = [fake.done({"code": 5, "description": "Door is locked"}, -1)]
    assert await hub.events() == []
    with pytest.raises(AtaCommandError, match="locked"):
        await command


async def test_lost_answer_is_not_resent(hub: AtaHub, fake: FakeHub) -> None:
    fake.lose = ACTION
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    assert opens(fake) == 1


@pytest.mark.usefixtures("no_delay")
async def test_result_that_cannot_be_read(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_state = 1
    fake.lose = MESSAGES
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    assert opens(fake) == 1


async def test_late_open_is_not_sent(
    hub: AtaHub, fake: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "COMMAND_MAX_AGE", 0.05)
    await hub.connect()
    async with hub._lock:  # a slow poll or login
        moves = [
            asyncio.create_task(c)
            for c in (hub.open(DOOR_A), hub.set_position(DOOR_A, 50))
        ]
        # Closing and stopping late is still better than not at all.
        safe = [asyncio.create_task(c) for c in (hub.stop(DOOR_A), hub.close(DOOR_A))]
        await asyncio.sleep(0.1)
    for move in moves:
        with pytest.raises(AtaCommandExpiredError):
            await move
    await asyncio.gather(*safe)
    sent = [r["action"]["cmd"] for p, r in fake.requests if p == ACTION]
    assert sent == [3, 4]


async def test_slow_connection_does_not_open_late(
    creds: Credentials, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hub that takes the connection but not the TLS handshake."""
    monkeypatch.setattr(client_module, "COMMAND_MAX_AGE", 0.1)
    held: list[Any] = []
    server = await asyncio.start_server(
        lambda reader, writer: held.append(writer), "127.0.0.1", 0
    )
    port = server.sockets[0].getsockname()[1]
    async with aiohttp.ClientSession() as http:
        hub = AtaHub("127.0.0.1", creds, http, port=port)
        hub._session_id = hub._session_secret = "s"
        hub._session_at = time.monotonic()
        with pytest.raises(AtaCommandExpiredError):
            await hub.open(DOOR_A)
    held[0].close()
    server.close()


@pytest.mark.parametrize("state", [1, -1])
async def test_unfinished_fetch_is_an_error(
    hub: AtaHub, fake: FakeHub, state: int
) -> None:
    message = {"processState": state, "data": "{}"}
    fake.replies[FETCH] = json.dumps({"messages": json.dumps([message])})
    with pytest.raises(AtaConnectionError, match="door list"):
        await hub.doors()
    fake.replies[FETCH] = json.dumps({"messages": "[]"})
    with pytest.raises(AtaConnectionError, match="door list"):
        await hub.status(DOOR_A)


async def test_hub_without_doors(hub: AtaHub, fake: FakeHub) -> None:
    fake.doors = {"devices": []}
    assert await hub.doors() == {}


@pytest.mark.usefixtures("no_delay")
async def test_events_older_than_a_full_read_are_dropped(
    hub: AtaHub, fake: FakeHub
) -> None:
    fake.action_state = 1
    fake.queue = [fake.done({"devices": [door(DOOR_A, "Left", 20)]})]
    await hub.open(DOOR_A)
    fake.doors = {"devices": [door(DOOR_A, "Left", 100)]}
    assert (await hub.doors())[DOOR_A].position == 100
    assert await hub.events() == []


@pytest.mark.parametrize(
    "reply",
    [
        "<html>busy</html>",
        "[]",
        json.dumps({"messages": "nope"}),
        json.dumps({"messages": 5}),
        json.dumps({"messages": json.dumps([None, "x", {"processState": 0}])}),
        json.dumps({"messages": json.dumps([{"processState": 0, "data": [1]}])}),
        json.dumps(
            {
                "messages": json.dumps(
                    [
                        {
                            "processState": 0,
                            "data": json.dumps(
                                {"devices": [{"deviceId": "d", "device": [1]}]}
                            ),
                        }
                    ]
                )
            }
        ),
    ],
)
async def test_malformed_replies(hub: AtaHub, fake: FakeHub, reply: str) -> None:
    fake.replies[FETCH] = reply
    with pytest.raises(AtaConnectionError):
        await hub.doors()


async def test_malformed_event_and_log(hub: AtaHub, fake: FakeHub) -> None:
    fake.queue = [
        fake.done({"devices": [{"deviceId": DOOR_A, "aux": [None]}]}),
        fake.done({"devices": [door(DOOR_B, "Right", 5)]}),
    ]
    assert [e.device_id for e in await hub.events()] == [DOOR_B]
    message = {"processState": 0, "data": json.dumps({"logs": ["x"]})}
    fake.replies["app/res/log"] = json.dumps({"messages": json.dumps([message])})
    with pytest.raises(AtaConnectionError):
        await hub.log(DOOR_A)


async def test_unknown_position(hub: AtaHub, fake: FakeHub) -> None:
    fake.doors = {"devices": [door(DOOR_A, "Left", 0, device={"position": None})]}
    assert (await hub.doors())[DOOR_A].state is DoorState.UNKNOWN
