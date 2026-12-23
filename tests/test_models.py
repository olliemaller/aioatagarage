from __future__ import annotations

import json
from typing import Any

import pytest

from aioatagarage import Credentials, DoorState
from aioatagarage.models import (
    DoorStatus,
    decode_action,
    encode_action,
    parse_events,
    parse_fetch,
    parse_sdk_info,
    position_command,
)


def test_position_command() -> None:
    assert position_command(5) == 32
    assert position_command(95) == 50
    for bad in (0, 3, 100):
        with pytest.raises(ValueError, match="position"):
            position_command(bad)


def test_actions_round_trip() -> None:
    for code in (2, 16, 257, 258):
        assert decode_action(encode_action(code)) == code
    assert decode_action({}) is None


def test_states() -> None:
    assert DoorStatus(device_id="a", position=50).state is DoorState.PARTIAL
    assert DoorStatus(device_id="a", position=50, rate=-5).state is DoorState.CLOSING
    assert DoorStatus(device_id="a", position=50, rate=-5).moving


def test_fetch_uses_device_order_when_no_id() -> None:
    body = {
        "deviceOrder": ["x1", "x2"],
        "devices": [
            {"name": "One", "device": {"position": 0}},
            {"name": "Two", "device": {"position": 100}},
            "junk",
        ],
    }
    doors = parse_fetch(body)
    assert doors["x2"].name == "Two"


@pytest.mark.parametrize(
    "body",
    [
        {"deviceOrder": ["a", None], "devices": [{"deviceId": "a"}, None]},
        {"deviceOrder": ["a", ""], "devices": [{"deviceId": "a"}, None]},
        {"deviceOrder": [None, "a"], "devices": [None, {"device": {}}]},
        {"devices": [{"deviceId": "a"}, None]},
    ],
)
def test_empty_slots_are_no_doors(body: dict[str, Any]) -> None:
    assert list(parse_fetch(body)) == ["a"]


def test_status_messages_and_alerts() -> None:
    body = {
        "devices": [
            {
                "deviceId": "d",
                "device": {"position": 0, "openPercentageSupported": False},
                "status": ["Battery low", {"text": "Beam blocked"}, {"x": 1}, 3, None],
                "log": {"text": "Beam", "alert": 1, "logId": 3, "time": 5},
            }
        ]
    }
    door = parse_fetch(body)["d"]
    assert door.status_messages == ("Battery low", "Beam blocked", '{"x": 1}', "3")
    assert not door.percent_supported
    assert door.activity is not None
    assert door.activity.is_alert


def test_events_skip_errors_and_junk() -> None:
    good = {"processState": 0, "data": json.dumps({"devices": [{"deviceId": "d"}]})}
    events = parse_events(
        [good, {"processState": -1, "data": "{}"}, {"data": "nope"}, {"data": "[]"}]
    )
    assert [e.device_id for e in events] == ["d"]


def test_credentials_round_trip() -> None:
    creds = Credentials(
        hub_id="h",
        phone_id="p",
        phone_password="pp",
        control_secret="c",
        user_password="u",
        devices=("a",),
    )
    data = json.loads(json.dumps(creds.as_dict()))
    assert Credentials.from_dict({**data, "extra": 1}) == creds


def test_sdk_info() -> None:
    info = parse_sdk_info({"bsid": "b", "name": "Home", "version": 1086})
    assert info.hub_id == "b"
    assert info.version == 1086
