"""One-time pairing: add this client to the hub as a new "phone".

In the ATA app: Settings, Users, pick or add a user, then Add new phone (or
Share). The app shows a one-time activation code and the user's password.

Steps, in the order the hub needs them:

1. Read the hub ID from its TLS certificate, and pin that certificate.
2. Redeem the code and password at ATA's cloud
   (`app/remoteregister`). It returns phoneId, phonePassword, the control
   secret and userId. This is the only cloud call this library ever makes.
3. `app/connect` once, to check the hub accepts the new phone.
4. `app/v3migrate`: register an RSA key and run an ECDH exchange, which gives
   the SDK secret.
5. SDK `auth`, then `setUserPassword` with the same old and new password.
   That clears the hub's "change password on first login" flag, which would
   otherwise block a client with no screen.
6. List the doors this phone may control.

Where the hub doesn't say which key signs an SDK step, the known candidates
are tried in turn.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterable
from dataclasses import dataclass
import json
import re
import secrets
import ssl
import time
from typing import Any
import uuid

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from .client import AtaHub
from .const import (
    CLOUD_HEADERS,
    CLOUD_URL,
    CONTROL_PORT,
    DEFAULT_CLIENT_NAME,
    SDK_HEADERS,
    SDK_PORT,
)
from .crypto import (
    control_decrypt,
    control_encrypt,
    hmac_b64,
    rsa_sign_b64,
    sdk_decrypt_tail,
    sdk_encrypt,
)
from .exceptions import (
    AtaAuthError,
    AtaCertificateError,
    AtaConnectionError,
    AtaGarageError,
    AtaPairingError,
)
from .models import MALFORMED, Credentials
from .transport import hub_ssl_context, read_hub_identity, unreachable

_P256_SPKI_HEADER = bytes.fromhex(
    "3059301306072a8648ce3d020106082a8648ce3d030107034200"
)
"""DER SubjectPublicKeyInfo header for a raw 65-byte P-256 point, which is
how the hub sends its half of the ECDH exchange."""

_NO_KEY = "NOKEY"


@dataclass(frozen=True)
class _Keys:
    rsa_key: rsa.RSAPrivateKey
    rsa_der_b64: str
    rsa_public_b64: str
    ec_key: ec.EllipticCurvePrivateKey
    ec_public_b64: str


def _make_keys() -> _Keys:
    """RSA-2048 and P-256 keys. Slow: run it in a thread."""
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der = rsa_key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # The hub wants a bare PKCS#1 public key, not SubjectPublicKeyInfo.
    public = rsa_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.PKCS1
    )
    ec_key = ec.generate_private_key(ec.SECP256R1())
    point = ec_key.public_key().public_numbers()
    raw_point = b"\x04" + point.x.to_bytes(32, "big") + point.y.to_bytes(32, "big")
    return _Keys(
        rsa_key=rsa_key,
        rsa_der_b64=base64.b64encode(der).decode(),
        rsa_public_b64=base64.b64encode(public).decode(),
        ec_key=ec_key,
        ec_public_b64=base64.b64encode(raw_point).decode(),
    )


# --------------------------------------------------- reading SDK replies


def reply_text(reply: dict[str, Any], secret: str) -> str:
    """Plain text of an SDK reply: JSON as sent, or the zero-IV decrypted tail."""
    raw = reply.get("response") or ""
    if not raw:
        return ""
    try:
        json.loads(raw)
    except ValueError:
        pass
    else:
        return str(raw)
    try:
        return sdk_decrypt_tail(secret, raw)
    except (TypeError, ValueError):
        return ""


_LOST_HEADS = ('{"data":{"', '{"data":[{"', '{"data":"', '{"data":{"key":"')
"""Guesses for a decrypted reply's lost first 16 bytes. `{"data":{"key":"`
is exactly one block, so for `auth` the session key's name is lost and only
its value starts the tail."""


def repair_reply(text: str) -> dict[str, Any] | None:
    """Rebuild a tail-only reply into JSON by trying each likely lost head."""
    for head in ("", *_LOST_HEADS):
        try:
            parsed = json.loads(head + text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def session_key_from(text: str) -> str | None:
    """The SDK session key in an `auth` reply."""
    if match := re.search(r'"key"\s*:\s*"([^"]+)"', text):
        return match.group(1)
    data = (repair_reply(text) or {}).get("data")
    if isinstance(data, dict) and isinstance(data.get("key"), str):
        return str(data["key"])
    return None


def error_code_from(text: str) -> int | None:
    """errorCode in an SDK reply, if any."""
    match = re.search(r'"errorCode"\s*:\s*(-?\d+)', text)
    return int(match.group(1)) if match else None


def device_ids_from(text: str) -> tuple[str, ...]:
    """Door IDs from `devicePermissions`, which is keyed by device ID."""
    if match := re.search(r'"devicePermissions"\s*:\s*(?=\{)', text):
        try:
            permissions, _ = json.JSONDecoder().raw_decode(text, match.end())
        except ValueError:
            pass
        else:
            if isinstance(permissions, dict):
                return tuple(str(k) for k in permissions)
    first = re.search(r'"devicePermissions"\s*:\s*\{"([^"]+)"', text)
    return (first.group(1),) if first else ()


# --------------------------------------------------------------- pairing


class _Pairer:
    def __init__(
        self,
        http: aiohttp.ClientSession,
        host: str,
        ssl_context: ssl.SSLContext,
        sdk_ssl_context: ssl.SSLContext,
        client_name: str,
        cloud_url: str,
    ) -> None:
        self.http = http
        self.host = host
        self.ssl = ssl_context
        self.sdk_ssl = sdk_ssl_context
        self.client_name = client_name
        self.cloud_url = cloud_url.rstrip("/")
        self.hub_id = ""
        self.phone_id = ""

    def url(self, port: int, path: str) -> str:
        return f"https://{self.host}:{port}/{path}"

    async def post(
        self, url: str, *, ssl_arg: ssl.SSLContext | bool, timeout: float, **kwargs: Any
    ) -> tuple[int, Any]:
        try:
            async with self.http.post(
                url,
                ssl=ssl_arg,
                allow_redirects=False,  # the request holds passwords
                timeout=aiohttp.ClientTimeout(total=timeout),
                **kwargs,
            ) as response:
                if response.status != 200:
                    return response.status, await response.text()
                return 200, await response.json(content_type=None)
        except TimeoutError as err:
            raise AtaConnectionError(f"timed out calling {url}") from err
        except aiohttp.ClientConnectorCertificateError as err:
            if url.startswith(self.cloud_url):  # not the hub's pinned certificate
                raise AtaConnectionError(f"{url} could not be verified") from err
            raise unreachable(url, err) from err
        except aiohttp.ClientError as err:
            raise unreachable(url, err) from err
        except ValueError as err:
            raise AtaConnectionError(f"unreadable reply from {url}") from err

    async def redeem(self, code: str, password: str) -> tuple[str, str, str]:
        status, reply = await self.post(
            f"{self.cloud_url}/app/remoteregister",
            # Not True: that would follow the session, which may not check.
            ssl_arg=await asyncio.to_thread(ssl.create_default_context),
            timeout=20,
            headers=CLOUD_HEADERS,
            json={
                "remoteRegistrationCode": code,
                "userPassword": password,
                "phoneName": self.client_name,
                "phoneModel": self.client_name,
            },
        )
        if status in (400, 401, 403, 404):
            raise AtaAuthError(
                f"the activation code or password was refused (HTTP {status})"
            )
        if status != 200 or not isinstance(reply, dict):
            raise AtaPairingError(f"cloud registration failed: HTTP {status}")
        # Names only: the rest of the reply is secret.
        if missing := [
            key
            for key in ("phoneId", "phonePassword", "phoneSecret")
            if not reply.get(key)
        ]:
            raise AtaPairingError(f"the cloud's reply has no {', '.join(missing)}")
        if reply.get("bsid") not in (None, "", self.hub_id):
            raise AtaPairingError("the activation code is for another hub")
        self.phone_id = str(reply["phoneId"])
        return (
            str(reply["phonePassword"]),
            str(reply["phoneSecret"]),
            str(reply.get("userId") or ""),
        )

    async def check(self, phone_password: str, password: str) -> None:
        status, reply = await self.post(
            self.url(CONTROL_PORT, "app/connect"),
            ssl_arg=self.ssl,
            timeout=10,
            json={
                "bsid": self.hub_id,
                "phoneId": self.phone_id,
                "phonePassword": phone_password,
                "userPassword": password,
                "communicationType": 3,
            },
        )
        if status in (401, 403):
            raise AtaAuthError("the hub refused the new phone")
        if status != 200:
            raise AtaPairingError(
                f"hub connect failed: HTTP {status} {str(reply)[:120]}"
            )

    async def migrate(
        self,
        keys: _Keys,
        control_secret: str,
        phone_password: str,
        password: str,
        sdk_password: str,
    ) -> str:
        """Register the RSA key and return the ECDH-derived SDK secret."""
        stamp = int(time.time() * 1000)
        payload = json.dumps(
            {
                "phoneKey": keys.rsa_public_b64,
                "newPhoneSecretPhoneHalf": keys.ec_public_b64,
                "newPhonePassword": sdk_password,
            },
            separators=(",", ":"),
        )
        data = control_encrypt(control_secret, str(stamp), payload)
        signature = base64.b64encode(
            keys.rsa_key.sign(data.encode(), padding.PKCS1v15(), hashes.SHA512())
        ).decode()
        status, reply = await self.post(
            self.url(CONTROL_PORT, "app/v3migrate"),
            ssl_arg=self.ssl,
            timeout=20,
            headers=SDK_HEADERS,
            json={
                "bsid": self.hub_id,
                "phoneId": self.phone_id,
                "phoneKey": keys.rsa_public_b64,
                "phonePassword": phone_password,
                "userPassword": password,
                "data": data,
                "time": stamp,
                "signature": signature,
            },
        )
        if status != 200:
            raise AtaPairingError(
                f"key upgrade failed: HTTP {status} {str(reply)[:120]}"
            )
        secret = control_secret
        migration = reply.get("migrationData") if isinstance(reply, dict) else None
        if migration:
            try:
                decoded = json.loads(
                    control_decrypt(
                        control_secret,
                        str(reply.get("phoneId") or self.phone_id),
                        migration,
                    )
                )
                if hub_half := decoded.get("newPhoneSecretHubHalf"):
                    hub_key = serialization.load_der_public_key(
                        _P256_SPKI_HEADER + base64.b64decode(hub_half)
                    )
                    if isinstance(hub_key, ec.EllipticCurvePublicKey):
                        shared = keys.ec_key.exchange(ec.ECDH(), hub_key)
                        secret = base64.b64encode(shared).decode()
            except (KeyError, TypeError, ValueError):
                pass  # keep the original secret; auth below tries both
        return secret

    async def hub_clock(self) -> int:
        try:
            status, reply = await self.post(
                self.url(SDK_PORT, "sdk/info"),
                ssl_arg=self.sdk_ssl,
                timeout=10,
                headers=SDK_HEADERS,
                data="",
            )
            if status == 200 and (mono := int(reply.get("mono") or 0)) > 0:
                return mono
        except (AtaConnectionError, *MALFORMED):
            pass
        return int(time.time() * 1000)

    async def sdk(
        self,
        rsa_der_b64: str,
        secret: str,
        command: dict[str, Any],
        keys: Iterable[str],
    ) -> dict[str, Any]:
        """One SDK call, trying each candidate MAC key until the hub takes one."""
        text = json.dumps(command, separators=(",", ":"))
        for key in keys:
            if not key:
                continue
            stamp = await self.hub_clock()
            request_id = "req" + uuid.uuid4().hex[:12]
            data = sdk_encrypt(secret, str(stamp), text)
            signed = f"{self.hub_id}:{self.phone_id}:{stamp}:{request_id}:{data}"
            try:
                status, reply = await self.post(
                    self.url(SDK_PORT, "sdk/message"),
                    ssl_arg=self.sdk_ssl,
                    timeout=15,
                    headers=SDK_HEADERS,
                    json={
                        "hubId": self.hub_id,
                        "phoneId": self.phone_id,
                        "requestId": request_id,
                        "time": stamp,
                        "request": data,
                        "signature": rsa_sign_b64(rsa_der_b64, signed),
                        "mac": _NO_KEY if key == _NO_KEY else hmac_b64(key, signed),
                    },
                )
            except AtaConnectionError:
                continue
            if (
                status == 200
                and isinstance(reply, dict)
                and reply.get("mac") != "INVALID"
            ):
                return reply
        return {}


async def pair(
    session: aiohttp.ClientSession,
    host: str,
    activation_code: str,
    password: str,
    *,
    client_name: str = DEFAULT_CLIENT_NAME,
    ssl_context: ssl.SSLContext | None = None,
    cloud_url: str = CLOUD_URL,
    hub_fingerprint: str = "",
) -> Credentials:
    """Pair with the hub at `host` and return credentials to store.

    The certificate the hub shows now is pinned in the credentials. When pairing
    again, pass the stored `hub_fingerprint`: a hub showing another certificate
    raises AtaCertificateError before anything is sent.

    The activation code works once. If pairing fails after the cloud step,
    make a new code in the app before trying again.
    """
    identity = await read_hub_identity(host, CONTROL_PORT)
    if hub_fingerprint not in ("", identity.fingerprint):
        raise AtaCertificateError(
            f"{host} shows a different certificate from the one pinned at pairing"
        )
    ctx = ssl_context or hub_ssl_context(identity.fingerprint)
    # The SDK port isn't pinned: it may not share the control port's certificate,
    # and what goes there is encrypted with a secret agreed over the pinned port.
    pairer = _Pairer(
        session, host, ctx, ssl_context or hub_ssl_context(), client_name, cloud_url
    )
    pairer.hub_id = identity.hub_id

    phone_password, control_secret, user_id = await pairer.redeem(
        "".join(activation_code.split()), password
    )
    await pairer.check(phone_password, password)

    keys = await asyncio.to_thread(_make_keys)
    sdk_password = secrets.token_urlsafe(24)
    sdk_secret = await pairer.migrate(
        keys, control_secret, phone_password, password, sdk_password
    )

    auth = await pairer.sdk(
        keys.rsa_der_b64,
        sdk_secret,
        {
            "path": "auth",
            "data": {
                "userPassword": password,
                "phonePassword": sdk_password,
                "temporary": False,
            },
        },
        (_NO_KEY, sdk_password, sdk_secret),
    )
    auth_text = reply_text(auth, sdk_secret)
    doors = device_ids_from(auth_text)

    if key := session_key_from(auth_text):
        data: dict[str, Any] = {"oldPassword": password, "newPassword": password}
        if user_id:
            data["userId"] = user_id
        reply = await pairer.sdk(
            keys.rsa_der_b64,
            sdk_secret,
            {"path": "setUserPassword", "data": data},
            (key, sdk_password, sdk_secret, _NO_KEY),
        )
        text = reply_text(reply, sdk_secret)
        if error_code_from(text) == 0:
            doors = doors or device_ids_from(text)

    credentials = Credentials(
        hub_id=pairer.hub_id,
        phone_id=pairer.phone_id,
        phone_password=phone_password,
        control_secret=control_secret,
        user_password=password,
        rsa_key_der_b64=keys.rsa_der_b64,
        sdk_phone_password=sdk_password,
        sdk_secret=sdk_secret,
        user_id=user_id,
        hub_fingerprint=identity.fingerprint,
    )
    # The control API lists every door; the SDK text is partly garbled, so
    # it only fills in if the control API can't answer.
    try:
        listed = await AtaHub(
            host, credentials, session, ssl_context=ctx, port=CONTROL_PORT
        ).device_ids()
    except AtaGarageError:
        listed = ()
    doors = listed or doors
    if not doors:
        raise AtaPairingError("paired, but the hub listed no doors")
    return Credentials.from_dict({**credentials.as_dict(), "devices": list(doors)})
