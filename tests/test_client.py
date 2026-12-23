from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import aiohttp
from aiohttp import web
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


def moving(device_id: str, position: int, rate: float) -> dict[str, Any]:
    return door(device_id, "x", 0, device={"position": position, "rate": rate})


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


UNREADABLE = {
    "listed door lost": '{"deviceOrder": ["a", "b"], "devices": [%s, null]}',
    "door without ID": '{"devices": [%s, {"device": {}}]}',
    "rate is NaN": '{"devices": [%s, {"deviceId": "b", "device": {"rate": NaN}}]}',
    "rate is infinite": '{"devices": [%s, {"deviceId": 1, "device": {"rate": 1e999}}]}',
    "cut short": '{"devices": [%s, {"dev',
    "no doors": '{"devices": []}',
}


@pytest.mark.usefixtures("no_delay")
@pytest.mark.parametrize("body", UNREADABLE.values(), ids=UNREADABLE)
@pytest.mark.parametrize(
    ("command", "before", "now"),
    [
        ("open", moving(DOOR_A, 50, 5), door(DOOR_A, "Left", 0)),
        ("close", moving(DOOR_A, 50, -5), door(DOOR_A, "Left", 100)),
        ("stop", door(DOOR_A, "Left", 50), moving(DOOR_A, 60, 5)),
    ],
)
async def test_unreadable_status_is_no_result(
    hub: AtaHub,
    fake: FakeHub,
    command: str,
    before: dict[str, Any],
    now: dict[str, Any],
    body: str,
) -> None:
    fake.action_state = 1
    fake.doors = {"devices": [now]}
    status = {
        "processState": 0,
        "data": body.replace("%s", json.dumps(now)),
    }
    fake.queue = [status]
    with pytest.raises(AtaNotConfirmedError):
        await getattr(hub, command)(DOOR_A)
    # Nor does an older status count, when a newer one can't be read.
    fake.queue = [fake.done({"devices": [before]}), status]
    with pytest.raises(AtaNotConfirmedError):
        await getattr(hub, command)(DOOR_A)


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
    fake.queue = [fake.done({"devices": [moving(DOOR_A, 20, 10)]})]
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


@pytest.mark.parametrize(
    "body",
    [
        '{"devices": [{"deviceId": "d", "device": {"position": 5, "rate": NaN}}]}',
        '{"devices": [{"deviceId": "d", "device": {"position": 5, "rate": 1e999}}]}',
        '{"deviceOrder": {"a": 1}, "devices": [{"device": {}}]}',
        '{"deviceOrder": "abc", "devices": [{"device": {"position": 0}}]}',
        '{"deviceOrder": "", "devices": []}',
        '{"deviceOrder": [null], "devices": [{"device": {"position": 0}}]}',
        '{"devices": [null]}',
        '{"deviceOrder": ["a", "b"], "devices": [{"deviceId": "a"}, null]}',
        '{"devices": [{"device": {"position": 0}}]}',
    ],
)
async def test_malformed_status(hub: AtaHub, fake: FakeHub, body: str) -> None:
    message = {"processState": 0, "data": body}
    fake.replies[FETCH] = json.dumps({"messages": json.dumps([message])})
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


async def test_unreachable_stop_was_not_sent(
    creds: Credentials, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close and stop have no deadline, but a failed connection is still certain."""
    timeouts: list[aiohttp.ClientTimeout] = []

    async def no_connection(self: Any, req: Any, traces: Any, timeout: Any) -> Any:
        timeouts.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(aiohttp.TCPConnector, "connect", no_connection)
    async with aiohttp.ClientSession() as http:
        hub = AtaHub("127.0.0.1", creds, http)
        hub._session_id = hub._session_secret = "s"
        hub._session_at = time.monotonic()
        with pytest.raises(AtaConnectionError):
            await hub.stop(DOOR_A)
    assert [(t.connect, t.total) for t in timeouts] == [(10, 15)]


async def start(*commands: Any) -> list[asyncio.Task[None]]:
    """Send commands and leave them waiting for their results."""
    tasks = [asyncio.create_task(c) for c in commands]
    await asyncio.sleep(0.05)
    return tasks


@pytest.fixture
def slow_result(monkeypatch: pytest.MonkeyPatch, fake: FakeHub) -> None:
    monkeypatch.setattr(client_module, "ASYNC_RESULT_DELAY", 0.1)
    fake.action_state = 1


@pytest.mark.usefixtures("slow_result")
async def test_refusal_with_two_commands_open(hub: AtaHub, fake: FakeHub) -> None:
    tasks = await start(hub.open(DOOR_A), hub.stop(DOOR_B))
    fake.doors = {"devices": [moving(DOOR_B, 50, 5)]}
    fake.queue = [fake.done({"code": 5, "description": "locked"}, -1)]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [type(r) for r in results] == [AtaNotConfirmedError] * 2
    assert opens(fake) == 2


@pytest.mark.usefixtures("slow_result")
async def test_late_refusal_of_a_command_given_up_on(
    hub: AtaHub, fake: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    fake.doors = {"devices": [moving(DOOR_A, 50, 5)]}
    (stop,) = await start(hub.stop(DOOR_A))
    fake.queue = [fake.done({"code": 5, "description": "locked"}, -1)]
    with pytest.raises(AtaNotConfirmedError):
        await stop


@pytest.mark.usefixtures("slow_result")
async def test_plain_result_with_two_commands_open(hub: AtaHub, fake: FakeHub) -> None:
    fake.doors = {"devices": [moving(DOOR_B, 50, 5)]}
    tasks = await start(hub.open(DOOR_A), hub.stop(DOOR_B))
    fake.queue = [fake.done({})]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [type(r) for r in results] == [AtaNotConfirmedError] * 2


@pytest.mark.usefixtures("no_delay")
async def test_status_older_than_the_command(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_state = 1
    fake.doors = {"devices": [moving(DOOR_A, 60, 10)]}
    old = [
        fake.done({"devices": [door(DOOR_A, "Left", 0)]}),
        fake.done({"devices": [moving(DOOR_A, 10, 10)]}),
    ]
    for command in (hub.close(DOOR_A), hub.set_light(DOOR_A, True)):
        fake.queue = list(old)
        with pytest.raises(AtaNotConfirmedError):
            await command
    fake.queue = list(old)
    with pytest.raises(AtaNotConfirmedError):
        await hub.set_parameter(DOOR_A, "auto_close_time", 0)


@pytest.mark.usefixtures("no_delay")
async def test_accepted_with_nothing_to_do(hub: AtaHub, fake: FakeHub) -> None:
    """Door A is closed, still, its light off and its remote lockout on."""
    fake.action_state = 1
    await hub.close(DOOR_A)
    await hub.stop(DOOR_A)
    await hub.set_light(DOOR_A, False)
    await hub.set_remote_lockout(DOOR_A, True)
    await hub.open(DOOR_B)
    fake.doors = {"devices": [door(DOOR_A, "Left", 50)]}
    await hub.set_position(DOOR_A, 50)
    for command in (
        hub.close(DOOR_A),
        hub.open(DOOR_A),
        hub.set_position(DOOR_A, 60),
        hub.set_light(DOOR_A, True),
        hub.set_auxiliary(DOOR_A, True),
        hub.command(DOOR_A, 5),
    ):
        with pytest.raises(AtaNotConfirmedError):
            await command


@pytest.mark.parametrize(
    ("position", "rate", "shown"),
    [(10, 10, True), (90, 10, False), (90, -10, True), (10, -10, False)],
)
@pytest.mark.usefixtures("no_delay")
async def test_moving_towards_a_position(
    hub: AtaHub, fake: FakeHub, position: int, rate: float, shown: bool
) -> None:
    fake.action_state = 1
    fake.doors = {"devices": [moving(DOOR_A, position, rate)]}
    command = hub.set_position(DOOR_A, 50)
    if shown:
        await command
    else:
        with pytest.raises(AtaNotConfirmedError):
            await command


@pytest.mark.parametrize("path", [ACTION, "app/connect"])
async def test_redirects_are_not_followed(
    hub: AtaHub, fake: FakeHub, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def moved(request: web.Request) -> web.Response:
        fake.raw.append(request.path.lstrip("/"))
        if len(fake.raw) > 1:
            return web.json_response({"sessionId": "s", "sessionSecret": "sess"})
        return web.Response(status=307, headers={"Location": f"/{path}"})

    if path == ACTION:
        await hub.connect()
    fake.redirect = moved
    with pytest.raises((AtaConnectionError, AtaNotConfirmedError), match="307"):
        await hub.open(DOOR_A)
    assert fake.raw == [path]


async def test_slow_login_uses_up_the_limit(
    hub: AtaHub, fake: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "COMMAND_MAX_AGE", 0.1)
    pause = {"userAccess": {"nextAccess": int(time.time() * 1000) + 200}}
    fake.session_reply = {"sessionId": "s", "sessionSecret": "sess", "data": pause}
    with pytest.raises(AtaCommandExpiredError):
        await hub.open(DOOR_A)
    assert len(fake.connects) == 1
    assert opens(fake) == 0


async def test_change_gets_a_session_that_lasts(hub: AtaHub, fake: FakeHub) -> None:
    await hub.connect()
    hub._session_at -= client_module.SESSION_LIFETIME - 2
    await hub.stop(DOOR_A)
    await hub.close(DOOR_A)
    assert fake.sessions == 1
    await hub.open(DOOR_A)
    assert fake.sessions == 2


async def outcome(task: asyncio.Task[None]) -> type[Any]:
    return type((await asyncio.gather(task, return_exceptions=True))[0])


@pytest.mark.parametrize("late", [({}, 0), ({"code": 5, "description": "late"}, -1)])
@pytest.mark.usefixtures("slow_result")
async def test_late_result_of_a_command_the_status_confirmed(
    hub: AtaHub, fake: FakeHub, late: tuple[Any, int]
) -> None:
    fake.doors = {"devices": [moving(DOOR_A, 20, 10)]}
    fake.queue = [fake.done(fake.doors)]
    await hub.open(DOOR_A)
    (stop,) = await start(hub.stop(DOOR_A))
    fake.queue = [fake.done(*late)]
    assert await outcome(stop) is AtaNotConfirmedError


@pytest.mark.usefixtures("no_delay")
async def test_own_late_result_frees_the_next_command(
    hub: AtaHub, fake: FakeHub
) -> None:
    fake.action_state = 1
    fake.doors = {"devices": [moving(DOOR_A, 20, 10)]}
    fake.queue = [fake.done(fake.doors)]
    await hub.open(DOOR_A)
    fake.queue = [fake.done({"code": 5, "description": "late"}, -1)]
    await hub.events()
    fake.queue = [fake.done({"code": 5, "description": "Not allowed"}, -1)]
    with pytest.raises(AtaCommandError, match="Not allowed"):
        await hub.stop(DOOR_A)


@pytest.mark.usefixtures("no_delay")
async def test_auxiliary_pulse(hub: AtaHub, fake: FakeHub) -> None:
    def aux(command: int) -> dict[str, Any]:
        entry = door(DOOR_A, "Left", 0, aux=[{"action": {"cmd": command}}])
        return fake.done({"devices": [entry]})

    fake.action_state = 1
    on, off = aux(19), aux(18)
    fake.queue = [on, off]
    await hub.set_auxiliary(DOOR_A, True)
    # Only for "on": an older "off" doesn't confirm turning it off.
    fake.queue = [off, on]
    with pytest.raises(AtaNotConfirmedError):
        await hub.set_auxiliary(DOOR_A, False)


@pytest.mark.parametrize(
    ("result", "expected"),
    [(({}, 0), type(None)), (({"code": 5}, -1), AtaCommandError)],
)
@pytest.mark.usefixtures("slow_result")
async def test_result_seen_before_the_hub_drops_off(
    hub: AtaHub, fake: FakeHub, result: tuple[Any, int], expected: type[Any]
) -> None:
    (task,) = await start(hub.open(DOOR_A))
    fake.queue = [fake.done(*result)]
    await hub.events()
    fake.lose = MESSAGES
    assert await outcome(task) is expected


@pytest.mark.usefixtures("slow_result")
async def test_late_result_of_a_cancelled_command(hub: AtaHub, fake: FakeHub) -> None:
    fake.doors = {"devices": [moving(DOOR_A, 20, 10)]}
    fake.hold = asyncio.Event()
    (cancelled,) = await start(hub.open(DOOR_A))
    assert opens(fake) == 1
    cancelled.cancel()
    assert await outcome(cancelled) is asyncio.CancelledError
    fake.hold.set()
    (stop,) = await start(hub.stop(DOOR_A))
    fake.queue = [fake.done({})]
    assert await outcome(stop) is AtaNotConfirmedError


@pytest.mark.usefixtures("no_delay")
async def test_command_cancelled_before_it_was_sent(hub: AtaHub, fake: FakeHub) -> None:
    await hub.connect()
    fake.action_state = 1
    async with hub._lock:
        (cancelled,) = await start(hub.open(DOOR_A))
        cancelled.cancel()
        assert await outcome(cancelled) is asyncio.CancelledError
    assert opens(fake) == 0
    fake.queue = [fake.done({})]
    await hub.set_parameter(DOOR_A, "light_time", 5)


@pytest.mark.usefixtures("slow_result")
async def test_late_result_of_a_command_whose_answer_was_lost(
    hub: AtaHub, fake: FakeHub
) -> None:
    fake.doors = {"devices": [moving(DOOR_A, 20, 10)]}
    fake.lose = ACTION
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    fake.lose = None
    (stop,) = await start(hub.stop(DOOR_A))
    fake.queue = [fake.done({})]
    assert await outcome(stop) is AtaNotConfirmedError


@pytest.mark.usefixtures("no_delay")
async def test_new_session_forgets_old_commands(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_state = 1
    with pytest.raises(AtaNotConfirmedError):
        await hub.open(DOOR_A)
    await hub.connect()
    fake.queue = [fake.done({})]
    await hub.set_parameter(DOOR_A, "light_time", 5)


@pytest.mark.usefixtures("no_delay")
async def test_refusal_beats_an_old_status(hub: AtaHub, fake: FakeHub) -> None:
    fake.action_state = 1
    on = door(DOOR_A, "Left", 0, aux=[{"action": {"cmd": 19}}])
    fake.queue = [
        fake.done({"devices": [on]}),
        fake.done({"code": 5, "description": "locked"}, -1),
    ]
    with pytest.raises(AtaCommandError, match="locked"):
        await hub.set_auxiliary(DOOR_A, True)


@pytest.mark.usefixtures("slow_result")
async def test_refusal_beats_a_status_read_by_someone_else(
    hub: AtaHub, fake: FakeHub
) -> None:
    (stop,) = await start(hub.stop(DOOR_A))
    fake.queue = [fake.done({"devices": [door(DOOR_A, "Left", 0)]})]
    await hub.events()
    fake.queue = [
        fake.done({"devices": [moving(DOOR_A, 20, 10)]}),
        fake.done({"code": 5, "description": "locked"}, -1),
    ]
    await hub.events()
    assert await outcome(stop) is AtaCommandError


@pytest.mark.usefixtures("no_delay")
async def test_refusal_during_the_final_status_read(
    hub: AtaHub, fake: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.action_state = 1
    status = hub.status

    async def refused_meanwhile(device_id: str) -> Any:
        fake.queue = [fake.done({"code": 5, "description": "locked"}, -1)]
        await hub.events()
        return await status(device_id)

    monkeypatch.setattr(hub, "status", refused_meanwhile)
    with pytest.raises(AtaCommandError, match="locked"):
        await hub.open(DOOR_B)  # its status shows open


@pytest.mark.usefixtures("no_delay")
async def test_command_cancelled_after_a_403_was_not_sent(
    hub: AtaHub, fake: FakeHub
) -> None:
    fake.action_state = 1
    await hub.connect()
    fake.refuse_next = 1
    pause = {"userAccess": {"nextAccess": int(time.time() * 1000) + 5000}}
    fake.session_reply = {"sessionId": "s", "sessionSecret": "sess", "data": pause}
    (cancelled,) = await start(hub.open(DOOR_A))
    assert len(fake.connects) == 2  # waiting in the new login
    cancelled.cancel()
    assert await outcome(cancelled) is asyncio.CancelledError
    assert opens(fake) == 1
    fake.queue = [fake.done({})]
    await hub.set_parameter(DOOR_A, "light_time", 5)


@pytest.mark.usefixtures("slow_result")
async def test_new_login_keeps_waiting_commands(hub: AtaHub, fake: FakeHub) -> None:
    (task,) = await start(hub.set_parameter(DOOR_A, "light_time", 5))
    await hub.connect()
    fake.queue = [fake.done({})]
    await task


@pytest.fixture
async def open_listed(hub: AtaHub, fake: FakeHub, slow_result: None) -> None:
    """Open was confirmed by the door's status, so its own result can still come."""
    fake.queue = [fake.done({"devices": [moving(DOOR_A, 20, 10)]})]
    await hub.open(DOOR_A)


@pytest.mark.usefixtures("open_listed")
async def test_unclear_refusal_beats_a_status_read_before(
    hub: AtaHub, fake: FakeHub
) -> None:
    (stop,) = await start(hub.stop(DOOR_A))
    fake.queue = [fake.done({"devices": [moving(DOOR_A, 20, 0)]})]
    await hub.events()
    fake.queue = [
        fake.done({"devices": [moving(DOOR_A, 20, 10)]}),
        fake.done({"code": 5, "description": "locked"}, -1),
    ]
    await hub.events()
    assert await outcome(stop) is AtaNotConfirmedError


@pytest.mark.usefixtures("open_listed")
async def test_unclear_refusal_beats_an_old_status(hub: AtaHub, fake: FakeHub) -> None:
    on = door(DOOR_A, "Left", 0, aux=[{"action": {"cmd": 19}}])
    fake.queue = [
        fake.done({"devices": [on]}),
        fake.done({"code": 5, "description": "locked"}, -1),
    ]
    with pytest.raises(AtaNotConfirmedError):
        await hub.set_auxiliary(DOOR_A, True)
