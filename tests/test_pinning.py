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
    AtaPairingError,
    Credentials,
    HubIdentity,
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
def cloud_headers() -> list[Any]:
    return []


@pytest.fixture
def cloud_reply() -> dict[str, str]:
    return {"phoneId": "phone", "phonePassword": "phone-pass", "phoneSecret": SECRET}


@pytest.fixture
async def cloud(
    cloud_reply: dict[str, str], cloud_headers: list[Any]
) -> AsyncIterator[tuple[str, list[Any]]]:
    seen: list[Any] = []
    headers = cloud_headers

    async def register(request: web.Request) -> web.Response:
        seen.append(await request.json())
        headers.append(request.headers)
        if request.query:
            return web.Response(status=308, headers={"Location": "/app/remoteregister"})
        return web.json_response(cloud_reply)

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


async def test_pairing_survives_an_unreadable_hub_clock(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one-time code is already spent when the hub's clock is read."""
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    monkeypatch.setattr(pairing, "SDK_PORT", server.port)
    fake.replies = {
        "app/v3migrate": "{}",
        "sdk/info": '{"mono": "x"}',
        "sdk/message": "{}",
    }
    creds = await pair(http, server.host, "code", "user-pass", cloud_url=cloud[0])
    assert creds.devices == (DOOR_A, DOOR_B)


@pytest.mark.parametrize("host", ["192.0.2..1", "x" * 64, "192.0.2.1\0"])
async def test_impossible_address(host: str) -> None:
    """A discovery answer can carry any text as its address."""
    with pytest.raises(AtaConnectionError):
        await read_hub_identity(host, timeout=1)


async def test_hub_swapped_while_pairing(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The certificate read first is the only one the new pairing is sent to."""

    async def earlier(host: str, port: int) -> HubIdentity:
        return HubIdentity(hub_id=HUB_ID, fingerprint="0" * 64)

    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    monkeypatch.setattr(pairing, "read_hub_identity", earlier)
    with pytest.raises(AtaCertificateError):
        await pair(http, server.host, "code", "user-pass", cloud_url=cloud[0])
    assert fake.connects == []


async def test_pairing_without_a_phone_secret(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    cloud_reply: dict[str, str],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    del cloud_reply["phoneSecret"]
    with pytest.raises(AtaPairingError, match="phoneSecret") as raised:
        await pair(http, server.host, "code", "user-pass", cloud_url=cloud[0])
    assert "phone-pass" not in str(raised.value)
    assert fake.connects == fake.raw == []


async def test_pairing_does_not_follow_redirects(
    http: aiohttp.ClientSession, cloud: tuple[str, list[Any]]
) -> None:
    url, seen = cloud
    context = pairing.hub_ssl_context()
    pairer = pairing._Pairer(http, "192.0.2.1", context, context, "x", url)
    status, _ = await pairer.post(
        f"{url}/app/remoteregister?moved=1", ssl_arg=False, timeout=5, json={}
    )
    assert status == 308
    assert len(seen) == 1


async def test_registers_the_way_the_ata_app_does(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    cloud_headers: list[Any],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seen on a real hub: codes from the ATA app are refused anywhere else."""
    assert pairing.CLOUD_URL == "https://ata.smartdoordevices.com"
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    monkeypatch.setattr(pairing, "SDK_PORT", server.port)
    fake.replies = {"app/v3migrate": "{}", "sdk/info": "{}", "sdk/message": "{}"}
    url, seen = cloud
    await pair(http, server.host, "12 34", "user-pass", cloud_url=url)
    assert seen == [
        {
            "remoteRegistrationCode": "1234",
            "userPassword": "user-pass",
            "phoneName": "HomeAssistant",
            "phoneModel": "HomeAssistant",
        }
    ]
    assert cloud_headers[0]["version"] == cloud_headers[0]["app-version"] == "2.21.1"
    assert cloud_headers[0]["platform"] == "android"
    assert cloud_headers[0]["User-Agent"].startswith("sddAndroid-2.21.1")


@pytest.mark.parametrize("session_checks", [True, False])
async def test_the_cloud_certificate_is_checked(
    server: TestServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    session_checks: bool,
) -> None:
    """The code and password never go to a server that can't prove who it is."""
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    seen: list[str] = []

    async def register(request: web.Request) -> web.Response:
        seen.append(await request.text())
        return web.Response(status=403)

    app = web.Application()
    app.router.add_post("/app/remoteregister", register)
    impostor = TestServer(app, scheme="https")
    tls = hub_tls(tmp_path / "impostor")
    tls.set_ciphers("DEFAULT")  # so only the certificate can be the problem
    await impostor.start_server(ssl=tls)
    try:
        connector = aiohttp.TCPConnector(ssl=session_checks)
        async with aiohttp.ClientSession(connector=connector) as http:
            with pytest.raises(AtaConnectionError, match="not be verified") as err:
                await pair(
                    http,
                    server.host,
                    "code",
                    "user-pass",
                    cloud_url=str(impostor.make_url("")),
                )
    finally:
        await impostor.close()
    assert not isinstance(err.value, AtaCertificateError)  # that one is the hub's
    assert seen == []


async def test_a_code_for_another_hub_is_refused(
    server: TestServer,
    http: aiohttp.ClientSession,
    cloud: tuple[str, list[Any]],
    cloud_reply: dict[str, str],
    fake: FakeHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pairing, "CONTROL_PORT", server.port)
    cloud_reply["bsid"] = "another-hub"
    with pytest.raises(AtaPairingError, match="another hub"):
        await pair(http, server.host, "code", "user-pass", cloud_url=cloud[0])
    assert fake.connects == []
