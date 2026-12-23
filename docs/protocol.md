# The SmartDoorDevices hub protocol

What this library knows about the hub inside ATA Syncro V3 openers. Everything
here was learnt from public research (see the README credits) and from talking
to a real hub.

## Ports

| Port | What |
|---|---|
| TCP 8989 | Control API, HTTPS (TLS 1.2, self-signed certificate from "Basestation CA") |
| TCP 8991 | SDK API, HTTPS. `POST /sdk/info` with `{}` answers without pairing |
| UDP 8453 | Discovery. Send `{"base":1}`, hubs answer with JSON |

The certificate's common name is the hub id (`bsid`). Anyone can make a certificate
with that name, so the library pins the SHA-256 of the control port's certificate
when it pairs. The SDK port isn't pinned: whether it shows the same certificate
hasn't been checked, and what is sent there is already encrypted.

## Sessions

`POST /app/connect` with `communicationType: 1` returns a `sessionId` and
`sessionSecret`. A session lasts about two minutes. The hub keeps one session per
paired phone, so two clients sharing credentials keep logging each other out (HTTP
403).

## Requests

Every call after connect is a POST of:

```json
{"bsid": "...", "sessionId": "...", "time": 1734750000000, "data": "...",
 "processId": "0", "sessionSig": "...", "phoneSig": "...", "isEncrypted": true}
```

- `data` is the JSON request, AES-128-CBC with key `MD5(control secret)` and IV
  `MD5(str(time))`, base64.
- `sessionSig` and `phoneSig` are HMAC-SHA256 of `"{time}:{data}"`, keyed with the
  session secret and the control secret.

The reply's `messages` is a JSON string holding a list. Each entry has a
`processState`: 0 done, 1 still running (poll `app/res/messages`), -1 failed.

## Endpoints

| Endpoint | What |
|---|---|
| `app/res/devices/fetch` | Every door with position, rate and the actions it offers |
| `app/res/action` | Run a command on a door |
| `app/res/messages` | Queue of changes since the last call |
| `app/res/base/info` | Hub name, serial, firmware, Wi-Fi |
| `app/res/log` | Activity log for one door |
| `app/res/devices/edit` | Write the timing parameters |

## Commands

| Code | Action |
|---|---|
| 2, 3, 4 | Open, stop, close |
| 5, 6, 7 | Presets (labels come from the hub) |
| 16 / 17 | Light on / off |
| 18 / 19 | Auxiliary output on / off |
| 20 / 21 | Remote lockout on / off |
| 258 / 257 | Phone lockout on / off (sent as `{"base": code - 256}`) |
| 32 to 49 | Position, `31 + percent / 5` for 5 to 95 % |

Each door lists the commands it offers. For a toggle it offers the command that
would flip it, so a door that offers "light off" has its light on.

## Timing parameters

`app/res/devices/edit` accepts `parameterLightTime`, `parameterAutoCloseTime`,
`parameterPEAutoCloseTime` and `parameterAuxOutputTime`, in seconds. No way to
read them back is known.

## Pairing

1. Read the hub id from the TLS certificate.
2. Redeem the activation code at the cloud (`/app/remoteregister`), which returns
   the phone id, phone password and control secret. This is the only cloud call.
3. `app/connect` with `communicationType: 3` to introduce the phone.
4. `app/v3migrate` with a new RSA-2048 key and a P-256 ECDH key. Current firmware
   needs this before it accepts the phone.
5. Authenticate on the SDK port and set the user password.
6. List the doors.

Step 2 doesn't verify the cloud's TLS certificate, because its chain has been seen
expired. Someone able to intercept that one request could read the activation code
and password. To turn verification on, capture first:

- the full chain the server sends (`openssl s_client -showcerts -servername
  version2.smartdoordevices.com -connect version2.smartdoordevices.com:443`), from
  two networks and on two dates;
- whether it verifies against the public CAs now;
- if not, whether its CA or key stays the same across a renewal, so it can be pinned.
