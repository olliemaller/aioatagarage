"""The hub's certificate is checked before anything secret is sent."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from aioatagarage import (
    AtaCertificateError,
    AtaConnectionError,
    AtaHub,
    Credentials,
    fetch_sdk_info,
    pair,
    pairing,
    read_hub_id,
    read_hub_identity,
)

from .fake_hub import DOOR_A, DOOR_B, HUB_ID, SECRET, FakeHub, hub_tls


@pytest.fixture
async def server(fake: FakeHub, tmp_path: Path) -> AsyncIterator[TestServer]:
    server = TestServer(fake.app, scheme="https")
    await server.start_server(ssl=hub_tls(tmp_path / "hub"))
    yield server
    await server.close()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as http:
        yield http


async def test_right_certificate(
    server: TestServer, http: aiohttp.ClientSession, creds: Credentials
) -> None:
    identity = await read_hub_identity(server.host, server.port or 0)
    assert identity.hub_id == HUB_ID == await read_hub_id(server.host, server.port or 0)
    pinned = replace(creds, hub_fingerprint=identity.fingerprint)
    assert await AtaHub(server.host, pinned, http, port=server.port or 0).doors()
    # Paired before pinning existed: still works, unchecked.
    assert await AtaHub(server.host, creds, http, port=server.port or 0).doors()


async def test_other_certificate_gets_nothing(
    server: TestServer, http: aiohttp.ClientSession, creds: Credentials, fake: FakeHub
) -> None:
    pinned = replace(creds, hub_fingerprint="0" * 64)
    hub = AtaHub(server.host, pinned, http, port=server.port or 0)
    with pytest.raises(AtaCertificateError):
        await hub.connect()
    # An open connection from an unpinned client isn't reused either.
    await AtaHub(server.host, creds, http, port=server.port or 0).connect()
    fake.connects.clear()
    with pytest.raises(AtaCertificateError):
        await hub.open(DOOR_A)
    assert fake.connects == []
    assert fake.raw == []


async def test_aiohttp_fingerprint_cannot_reach_the_hub(
    server: TestServer, http: aiohttp.ClientSession
) -> None:
    """Why hub_ssl_context checks the pin itself."""
    identity = await read_hub_identity(server.host, server.port or 0)
    pin = aiohttp.Fingerprint(bytes.fromhex(identity.fingerprint))
    with pytest.raises(aiohttp.ClientConnectorError):
        await http.post(server.make_url("/app/connect"), ssl=pin, json={})


@pytest.fixture
async def cloud() -> AsyncIterator[tuple[str, list[Any]]]:
    seen: list[Any] = []

    async def register(request: web.Request) -> web.Response:
        seen.append(await request.json())
        return web.json_response(
            {"phoneId": "phone", "phonePassword": "phone-pass", "phoneSecret": SECRET}
        )

    app = web.Application()
    app.router.add_post("/app/remoteregister", register)
    server = TestServer(app)
    await server.start_server()
    yield str(server.make_url("")), seen
    await server.close()


async def test_pairing_pins_the_certificate(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    monkeypatch.setattr(pairing, "SDK_PORT", server.port)
    fake.replies = {"app/v3migrate": "{}", "sdk/info": "{}", "sdk/message": "{}"}
    url, seen = cloud
    creds = await pair(http, server.host, "code", "user-pass", cloud_url=url)
    identity = await read_hub_identity(server.host, server.port or 0)
    assert creds.hub_fingerprint == identity.fingerprint
    assert creds.devices == (DOOR_A, DOOR_B)
    seen.clear()
    fake.connects.clear()
    with pytest.raises(AtaCertificateError):
        await pair(
            http,
            server.host,
            "code",
            "user-pass",
            cloud_url=url,
            hub_fingerprint="0" * 64,
        )
    assert seen == []
    assert fake.connects == []


async def test_unreadable_pairing_and_info_replies(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    fake.replies = {"app/v3migrate": "<html>", "sdk/info": "<html>"}
    with pytest.raises(AtaConnectionError):
        await pair(http, server.host, "code", "user-pass", cloud_url=cloud[0])
    with pytest.raises(AtaConnectionError):
        await fetch_sdk_info(http, server.host, port=server.port or 0)
    fake.replies = {"sdk/info": '{"bsid": "b", "version": "x"}'}
    with pytest.raises(AtaConnectionError):
        await fetch_sdk_info(http, server.host, port=server.port or 0)
