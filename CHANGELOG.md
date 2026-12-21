# Changelog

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
