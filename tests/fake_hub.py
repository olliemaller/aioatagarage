"""An in-process fake hub speaking the control protocol over plain HTTP."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import datetime
import json
from pathlib import Path
import ssl
from typing import Any

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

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


def hub_tls(folder: Path) -> ssl.SSLContext:
    """A server context like the hub's: own certificate, one old cipher."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, HUB_ID)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=2))
        .not_valid_after(now - datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    folder.mkdir()
    pem = folder / "hub.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("ECDHE-RSA-AES256-SHA:@SECLEVEL=0")
    context.load_cert_chain(pem)
    return context


class FakeHub:
    def __init__(self) -> None:
        self.app = web.Application()
        self.app.router.add_post("/app/connect", self.connect)
        self.app.router.add_post("/{path:.*}", self.call)
        self.sessions = 0
        self.connects: list[dict[str, Any]] = []
        self.session_reply: Any = None
        self.replies: dict[str, Any] = {}
        """Raw answers by path, in place of the normal ones."""
        self.lose: str | None = None
        """A path to drop the connection on, after reading the request."""
        self.redirect: Callable[[web.Request], Awaitable[web.Response]] | None = None
        self.hold: asyncio.Event | None = None
        """Commands get no answer until this is set."""
        self.raw: list[str] = []
        """Every path that arrived, answered or not."""
        self.refuse_next = 0
        self.requests: list[tuple[str, Any]] = []
        self.doors = {
            "devices": [door(DOOR_A, "Left", 0), door(DOOR_B, "Right", 100)],
        }
        self.queue: list[dict[str, Any]] = []
        self.action_state = 0
        self.action_error: dict[str, Any] | None = None

    async def connect(self, request: web.Request) -> web.Response:
        if self.redirect:
            return await self.redirect(request)
        body = await request.json()
        self.connects.append(body)
        if self.session_reply is not None:
            return web.json_response(self.session_reply)
        if body.get("phonePassword") != "phone-pass":
            return web.Response(status=403)
        self.sessions += 1
        return web.json_response(
            {"sessionId": f"s{self.sessions}", "sessionSecret": "sess"}
        )

    async def call(self, request: web.Request) -> web.Response:
        if self.redirect:
            return await self.redirect(request)
        path = request.match_info["path"]
        body = await request.json() if request.can_read_body else {}
        self.raw.append(path)
        if self.hold and path == "app/res/action":
            await self.hold.wait()
        if path == self.lose:
            assert request.transport is not None
            request.transport.close()
        if path in self.replies:
            return web.Response(text=self.replies[path])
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
