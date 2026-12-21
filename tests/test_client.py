from __future__ import annotations

import json

import pytest

from aioatagarage import AtaAuthError, AtaCommandError, AtaHub, Credentials, DoorState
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


async def test_refused_twice(hub: AtaHub, fake: FakeHub) -> None:
    fake.refuse_next = 2
    with pytest.raises(AtaAuthError):
        await hub.doors()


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
