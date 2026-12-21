from __future__ import annotations

from collections.abc import AsyncIterator

import aiohttp
from aiohttp.test_utils import TestServer
import pytest

from aioatagarage import AtaHub, Credentials

from .fake_hub import HUB_ID, SECRET, FakeHub


@pytest.fixture
def fake() -> FakeHub:
    return FakeHub()


@pytest.fixture
def creds() -> Credentials:
    return Credentials(
        hub_id=HUB_ID,
        phone_id="phone",
        phone_password="phone-pass",
        control_secret=SECRET,
        user_password="user-pass",
    )


@pytest.fixture
async def hub(fake: FakeHub, creds: Credentials) -> AsyncIterator[AtaHub]:
    server = TestServer(fake.app)
    await server.start_server()
    async with aiohttp.ClientSession() as http:
        yield AtaHub(server.host, creds, http, port=server.port or 0, scheme="http")
    await server.close()
