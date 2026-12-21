"""An in-process fake hub speaking the control protocol over plain HTTP."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web

from aioatagarage.crypto import control_decrypt, hmac_b64

HUB_ID = "TESTHUB0000000000000001"
SECRET = "control-secret"
DOOR_A = "doorAAAA"
DOOR_B = "doorBBBB"


def door(device_id: str, name: str, position: int, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "deviceId": device_id,
        "name": name,
        "device": {"position": position, "rate": 0},
        "aux": [
            {"title": "Light", "action": {"cmd": 16}},
            {"title": "Pet", "action": {"cmd": 5}},
            {"title": "Remote lockout", "action": {"cmd": 21}},
            {"title": "Phone lockout", "action": {"base": 2}},
        ],
        "status": [],
        "log": {"text": "Closed by Remote", "time": 1, "logId": 7, "source": 2},
    }
    entry.update(extra)
    return entry


class FakeHub:
    def __init__(self) -> None:
        self.app = web.Application()
        self.app.router.add_post("/app/connect", self.connect)
        self.app.router.add_post("/{path:.*}", self.call)
        self.sessions = 0
        self.refuse_next = 0
        self.requests: list[tuple[str, Any]] = []
        self.doors = {
            "devices": [door(DOOR_A, "Left", 0), door(DOOR_B, "Right", 100)],
        }
        self.queue: list[dict[str, Any]] = []
        self.action_state = 0
        self.action_error: dict[str, Any] | None = None

    async def connect(self, request: web.Request) -> web.Response:
        body = await request.json()
        if body.get("phonePassword") != "phone-pass":
            return web.Response(status=403)
        self.sessions += 1
        return web.json_response(
            {"sessionId": f"s{self.sessions}", "sessionSecret": "sess"}
        )

    async def call(self, request: web.Request) -> web.Response:
        path = request.match_info["path"]
        body = await request.json()
        signed = f"{body['time']}:{body['data']}"
        assert body["bsid"] == HUB_ID
        assert body["sessionSig"] == hmac_b64("sess", signed)
        assert body["phoneSig"] == hmac_b64(SECRET, signed)
        if self.refuse_next:
            self.refuse_next -= 1
            return web.Response(status=403)
        plain = (
            control_decrypt(SECRET, str(body["time"]), body["data"])
            if body["data"]
            else ""
        )
        req = json.loads(plain) if plain else None
        self.requests.append((path, req))
        return web.json_response({"messages": json.dumps(self.answer(path, req))})

    def done(self, data: Any, state: int = 0) -> dict[str, Any]:
        return {"processState": state, "data": json.dumps(data)}

    def answer(self, path: str, req: Any) -> list[dict[str, Any]]:
        if path == "app/res/devices/fetch":
            return [self.done(self.doors)]
        if path == "app/res/messages":
            out, self.queue = self.queue, []
            return out
        if path == "app/res/base/info":
            return [
                self.done(
                    {
                        "Hub Name": "Home",
                        "AP Name": "ATA51001C00",
                        "Hub Firmware": " FW101-123 ",
                        "Wi-Fi Signal": "Excellent",
                    }
                )
            ]
        if path == "app/res/log":
            return [
                self.done(
                    {
                        "logs": [
                            {"text": "Opened", "time": 2, "logId": 9, "logType": 1},
                            {"text": "hidden", "time": 1, "logId": 8, "logType": 0},
                        ]
                    }
                )
            ]
        if path in ("app/res/action", "app/res/devices/edit"):
            if self.action_error is not None:
                return [self.done(self.action_error, -1)]
            return [self.done({}, self.action_state)]
        return []
