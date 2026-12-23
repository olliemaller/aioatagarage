# aioatagarage

[![PyPI](https://img.shields.io/pypi/v/aioatagarage?style=for-the-badge&color=FFFFFF&labelColor=000000)](https://pypi.org/project/aioatagarage/)
[![Checks](https://img.shields.io/github/actions/workflow/status/olliemaller/aioatagarage/ci.yml?branch=main&style=for-the-badge&label=checks&labelColor=000000)](https://github.com/olliemaller/aioatagarage/actions/workflows/ci.yml)
[![Licence](https://img.shields.io/badge/licence-MIT-FFFFFF?style=for-the-badge&labelColor=000000)](https://github.com/olliemaller/aioatagarage/blob/main/LICENSE)
[![maller.com.au](https://img.shields.io/badge/Site-maller.com.au-FFFFFF?style=for-the-badge&labelColor=000000)](https://maller.com.au/)

**Async Python client for ATA Syncro garage door openers, over your local network.**
No cloud after pairing.

ATA's Syncro V3 openers (and B&D openers with a Smart Phone Control hub) carry a
built-in Wi-Fi hub made by SmartDoorDevices. The ATA app talks to it over HTTPS on
port 8989. This library speaks the same protocol.

| | |
|---|---|
| Open, close, stop | ✓ |
| Position (5 % steps, where the opener supports it) | ✓ |
| Partial-open presets (pet, parcel, ventilation) | ✓ |
| Light, auxiliary output, remote lockout, phone lockout | ✓ |
| Door state with movement rate | ✓ |
| Activity log and live change events | ✓ |
| Light time, auto-close, beam auto-close, aux time | ✓ (write only) |
| Hub status messages (warnings the hub reports) | ✓ |
| Hub discovery (UDP 8453) | ✓ |
| Several doors on one hub | ✓ |

It powers the [ATA Garage](https://github.com/olliemaller/ha-ata-garage)
integration for Home Assistant.

> [!IMPORTANT]
> **Unofficial.** Not affiliated with or endorsed by ATA (Automatic Technology
> Australia), B&D or SmartDoorDevices. Their names are used here only to describe
> compatibility.

## Install

```sh
pip install aioatagarage
```

Python 3.12 or later.

## Pair

The hub only talks to phones it has paired with. Give this library its own user:

1. In the ATA app, open **Settings → Users → Add user** and note the activation
   code and password it shows.
2. Pair:

   ```sh
   aioatagarage pair 192.0.2.10
   ```

   You are asked for the code and password. The credentials are saved to
   `~/.config/aioatagarage/credentials.json` (mode 600).

Pairing also records the hub's certificate. From then on credentials are only sent
to a device that shows the same one. If the hub's certificate really changes
(`AtaCertificateError`), pair again.

> [!WARNING]
> The one cloud call in pairing doesn't verify the server's certificate, so pair
> on a network you trust. [docs/protocol.md](docs/protocol.md#pairing) has the
> details.

Use a separate app user for each program. The hub keeps one session per user, so
two programs sharing one user keep logging each other out.

## Use it

```python
import asyncio
import json
from pathlib import Path

import aiohttp

from aioatagarage import AtaHub, Credentials


async def main() -> None:
    path = Path.home() / ".config/aioatagarage/credentials.json"
    creds = Credentials.from_dict(json.loads(path.read_text()))
    async with aiohttp.ClientSession() as http:
        hub = AtaHub("192.0.2.10", creds, http)
        for door in (await hub.doors()).values():
            print(door.name, door.state, door.position)
            await hub.set_light(door.device_id, True)
        for event in await hub.events():
            print(event)


asyncio.run(main())
```

A command returns once the hub reports it done or the door's status shows what you
asked for. The hub doesn't say which command a result belongs to, so there are
limits: any movement of the door confirms a preset, and any movement towards it a set
position, even one that began just before the command. A status showing the auxiliary
output on confirms turning it on, even one from just before. `set_parameter` can't be
checked against the door's status.

For up to a few minutes after another command (until the next login), a result may not
be told apart from the earlier command's. In that time `set_parameter` may stay
unconfirmed, and a refusal may raise `AtaNotConfirmedError` instead of
`AtaCommandError`, even for a command that worked if it was the other one that was
refused.

Two errors need care, because nothing is sent again for you:

- `AtaCommandExpiredError`: the hub wasn't ready within 10 seconds, so the command
  was **not** sent. Close, stop, light and lockout commands never expire.
- `AtaNotConfirmedError`: it was sent, but no result came. The door **may** have
  moved, so read its state first.

## Command line

```sh
aioatagarage discover          # find hubs on this network
aioatagarage info 192.0.2.10   # ask a hub who it is (no pairing needed)
aioatagarage pair 192.0.2.10   # pair, saving credentials
aioatagarage status 192.0.2.10 # every door
aioatagarage log 192.0.2.10    # the activity log
```

## How it works

[docs/protocol.md](docs/protocol.md) describes the protocol.

## Credits

The protocol was worked out by others first. This is a fresh implementation, but
it would not exist without:

- [haids3/bnd-garage-client](https://github.com/haids3/bnd-garage-client) (MIT)
- THE-MAVER1CK's research into the SmartDoorDevices app
- [dgaust/bnd-garage](https://github.com/dgaust/bnd-garage) (MIT)

## Licence

MIT. See [LICENSE](LICENSE).
