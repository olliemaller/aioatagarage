"""Find hubs on the LAN without knowing their address.

The app broadcasts the UDP datagram {"base":1} to port 8453 and listens for a
second. Each hub answers with JSON such as:

    {"bsid":"<hub id>","name":"Home","ip":"192.0.2.10","version":"1.5.1086",
     "mode":2,"protocol":"BROADCAST","base":2,"clock":<ms>,"mono":<ms>}

No credentials are needed, and a hub also answers a probe sent to its own
address. Nothing proves who sent an answer: compare read_hub_identity() with the
stored fingerprint before following a hub to a new address.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import socket
import time

from .const import DISCOVERY_PORT
from .models import MALFORMED

PROBE = b'{"base":1}'
BROADCAST = "255.255.255.255"


@dataclass(frozen=True, kw_only=True)
class DiscoveredHub:
    """One hub's answer to a discovery probe."""

    hub_id: str
    name: str
    ip: str
    version: str = ""
    mode: int = 0


def parse_discovery(data: bytes) -> DiscoveredHub | None:
    """A discovery answer, or None for anything else."""
    try:
        body = json.loads(data.decode("utf-8", errors="replace"))
        if not isinstance(body, dict) or not body.get("bsid") or not body.get("ip"):
            return None
        return DiscoveredHub(
            hub_id=str(body["bsid"]),
            name=str(body.get("name") or ""),
            ip=str(body["ip"]),
            version=str(body.get("version") or ""),
            mode=int(body.get("mode") or 0),
        )
    except MALFORMED:
        return None


class _Listener(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, DiscoveredHub] = {}

    def datagram_received(self, data: bytes, addr: tuple[str | int, ...]) -> None:
        if (hub := parse_discovery(data)) is not None:
            self.found[hub.hub_id] = hub


async def discover(
    target: str = BROADCAST, timeout: float = 1.5, port: int = DISCOVERY_PORT
) -> list[DiscoveredHub]:
    """Probe `target` (the LAN broadcast by default); return every hub that answers."""
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    sock.bind(("", 0))
    transport, listener = await loop.create_datagram_endpoint(_Listener, sock=sock)
    try:
        deadline = time.monotonic() + timeout
        # Two probes: Wi-Fi drops the odd datagram.
        for _ in range(2):
            transport.sendto(PROBE, (target, port))
            await asyncio.sleep(max(0.0, min(timeout / 2, deadline - time.monotonic())))
    finally:
        transport.close()
    return list(listener.found.values())


async def find(hub_id: str, timeout: float = 1.5) -> DiscoveredHub | None:
    """Look for one hub by ID, for example after its address changed."""
    for hub in await discover(timeout=timeout):
        if hub.hub_id == hub_id:
            return hub
    return None
