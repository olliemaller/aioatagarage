from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket

import pytest

from aioatagarage import __main__ as cli
from aioatagarage.discovery import discover, parse_discovery

ANSWER = {"bsid": "hub1", "name": "Home", "ip": "127.0.0.1", "version": "1.5.1086"}


def test_parse_discovery() -> None:
    hub = parse_discovery(json.dumps(ANSWER).encode())
    assert hub is not None
    assert hub.hub_id == "hub1"
    assert parse_discovery(b"nope") is None
    assert parse_discovery(b'{"bsid":"x"}') is None
    assert parse_discovery(b'{"bsid":"x","ip":"192.0.2.1","mode":"y"}') is None


class _Responder(asyncio.DatagramProtocol):
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str | int, ...]) -> None:
        assert data == b'{"base":1}'
        self.transport.sendto(json.dumps(ANSWER).encode(), addr)  # type: ignore[attr-defined]


async def test_discover_against_local_responder() -> None:
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        _Responder, local_addr=("127.0.0.1", 0), family=socket.AF_INET
    )
    port = transport.get_extra_info("sockname")[1]
    try:
        hubs = await discover("127.0.0.1", timeout=0.3, port=port)
    finally:
        transport.close()
    assert [h.hub_id for h in hubs] == ["hub1"]


def test_cli_status_with_missing_credentials(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        cli.main(["status", "127.0.0.1", "--credentials", str(tmp_path / "x.json")])


def test_cli_save_is_private(tmp_path: Path) -> None:
    from aioatagarage import Credentials

    path = tmp_path / "sub" / "c.json"
    creds = Credentials(
        hub_id="h",
        phone_id="p",
        phone_password="x",
        control_secret="c",
        user_password="u",
    )
    cli._save(path, creds)
    assert path.stat().st_mode & 0o777 == 0o600
    assert cli._load(path) == creds


def test_cli_info_unreachable(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["info", "127.0.0.1"]) == 1
    assert "error" in capsys.readouterr().err
