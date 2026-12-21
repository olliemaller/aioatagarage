"""Command line: `aioatagarage discover|info|pair|status|log`.

Credentials are kept in a JSON file (mode 600). The activation code and
password are typed at a prompt, never passed as arguments.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import getpass
import json
import os
from pathlib import Path
import sys

import aiohttp

from . import __version__
from .client import AtaHub, fetch_sdk_info
from .discovery import discover
from .exceptions import AtaGarageError
from .models import Credentials
from .pairing import pair


def _load(path: Path) -> Credentials:
    return Credentials.from_dict(json.loads(path.read_text()))


def _save(path: Path, creds: Credentials) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(creds.as_dict(), handle, indent=2)


async def _run(args: argparse.Namespace) -> int:
    if args.command == "discover":
        hubs = await discover(timeout=args.timeout)
        for hub in hubs:
            print(json.dumps(asdict(hub)))
        return 0 if hubs else 1
    async with aiohttp.ClientSession() as http:
        if args.command == "info":
            print(json.dumps(asdict(await fetch_sdk_info(http, args.host))))
            return 0
        if args.command == "pair":
            code = (await asyncio.to_thread(input, "Activation code: ")).strip()
            password = os.environ.get("ATA_PASSWORD") or await asyncio.to_thread(
                getpass.getpass, "Password: "
            )
            creds = await pair(http, args.host, code, password, client_name=args.name)
            _save(args.credentials, creds)
            print(f"Paired with hub {creds.hub_id}, doors {', '.join(creds.devices)}.")
            print(f"Credentials saved to {args.credentials}")
            return 0
        client = AtaHub(args.host, _load(args.credentials), http)
        if args.command == "status":
            for door in (await client.doors()).values():
                print(
                    json.dumps(
                        {
                            "device_id": door.device_id,
                            "name": door.name,
                            "state": door.state.value,
                            "position": door.position,
                            "light": door.light.is_on if door.light else None,
                            "status": list(door.status_messages),
                            "last": door.activity.text if door.activity else None,
                        }
                    )
                )
            return 0
        if args.command == "log":
            for device_id in await client.device_ids():
                for entry in await client.log(device_id):
                    print(json.dumps(asdict(entry)))
            return 0
    return 2


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(prog="aioatagarage")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    found = sub.add_parser("discover", help="find hubs on this network")
    found.add_argument("--timeout", type=float, default=2.0)
    info = sub.add_parser("info", help="ask a hub who it is (no pairing needed)")
    info.add_argument("host")
    default_creds = Path.home() / ".config" / "aioatagarage" / "credentials.json"
    for name, text in (
        ("pair", "pair with a hub using a code from the ATA app"),
        ("status", "show every door"),
        ("log", "print the activity log"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("host")
        cmd.add_argument("--credentials", type=Path, default=default_creds)
        if name == "pair":
            cmd.add_argument("--name", default="aioatagarage")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except AtaGarageError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
