# Changelog

## 0.2.1

- Pairing works with codes from the ATA app. They are redeemed at ATA's own server,
  `ata.smartdoordevices.com`: the server used before belongs to another brand and
  refused every code.
- The server's certificate is now checked, so the code and password can't be read
  on the way.
- Only codes from the ATA app can be redeemed. For another brand on the same hub, pass
  its server as `cloud_url`; its certificate must verify. Existing pairings carry on.
- Spaces inside the activation code are ignored.
- A code made for another hub stops pairing with a clear `AtaPairingError`.

## 0.2.0

- The hub's certificate is pinned at pairing (`Credentials.hub_fingerprint`). A
  device showing another one raises `AtaCertificateError` before any credential
  is sent. Credentials saved by 0.1.0 have no pin and work as before, unchecked:
  pair again, or add the fingerprint from `read_hub_identity()`.
- Commands and `set_parameter` wait for the hub's result (up to three looks, 1.5
  seconds apart), or until the door's status shows what was asked. If neither
  comes, or the connection drops after sending, they raise `AtaNotConfirmedError`
  instead of returning as if they had worked. They are never sent again on their
  own.
- A refusal is only blamed on a command when it can't be about another one. If it
  can, the commands raise `AtaNotConfirmedError`, whatever the door's status shows.
- A command that can't be sent within 10 seconds raises `AtaCommandExpiredError`
  and is not sent. Close, stop, light and lockout commands have no limit.
- Redirects are not followed, so credentials stay with the hub and a command can't
  be repeated.
- Pairing stops with `AtaPairingError` if the cloud sends no secret for the phone.
- `doors()` and `status()` raise `AtaConnectionError` when the hub sends no door
  list, instead of returning no doors.
- `doors()` drops events picked up before it, so they can't undo a newer status.
- A session refused twice, or a login answered without a session, is now an
  `AtaConnectionError`. `AtaAuthError` means the hub refused the credentials.
- Malformed replies raise `AtaConnectionError`, and an unknown (null) position
  reads as unknown, instead of raising `TypeError` and the like.
- An address that can't be a host name, typed or in a discovery answer, raises
  `AtaConnectionError` instead of `UnicodeError` or `ValueError`.
- An unreadable hub clock no longer breaks off pairing after the activation code is
  spent.
- A door rate that isn't a finite number, a `deviceOrder` that isn't a list, or a
  door that can't be read or has no ID, is a malformed reply too. Before, such a
  door could be left out, or show up as an extra one. An empty slot in the list
  isn't a door.
- A door status that can't be read no longer passes for the result of a command.

## 0.1.0

Released 21 December 2026. First release.

- Pairing with an activation code from the ATA app, including the hub's key
  upgrade, so a fresh user works on current hub firmware.
- Session handling: one login shared by every call, renewed before it expires
  and once more if the hub refuses it.
- Open, close, stop, position, presets, light, auxiliary output, remote and
  phone lockouts, and the advanced timing parameters.
- Door status matched by device id, so a hub with several doors reports each
  door correctly (other clients read the first door for every door).
- Activity log, live change events and hub status messages.
- Hub discovery over UDP and an `aioatagarage` command line tool.
