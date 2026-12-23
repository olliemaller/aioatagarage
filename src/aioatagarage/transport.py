"""TLS for the hub's self-signed, old-cipher endpoint."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import hashlib
import socket
import ssl

import aiohttp
from cryptography import x509

from .const import CONTROL_PORT
from .exceptions import AtaCertificateError, AtaConnectionError


@dataclass(frozen=True, kw_only=True)
class HubIdentity:
    """What a hub's TLS certificate says."""

    hub_id: str
    fingerprint: str
    """SHA-256 of the certificate, in hex."""


def _fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def hub_ssl_context(fingerprint: str = "") -> ssl.SSLContext:
    """An SSL context that can talk to the hub at all.

    The hub's certificate is signed by the maker's private CA and it only
    offers TLS 1.2 with ECDHE-RSA-AES256-SHA, so verification is off and the
    security level is lowered.

    With a `fingerprint`, the handshake fails unless the certificate matches it,
    so nothing is sent to an impostor. aiohttp.Fingerprint can't do this: aiohttp
    pairs it with its own SSL context, which doesn't offer the hub's old cipher.
    asyncio and aiohttp honour the check; `wrap_socket` doesn't.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with contextlib.suppress(AttributeError, ValueError):
        context.minimum_version = ssl.TLSVersion.TLSv1
    with contextlib.suppress(ssl.SSLError):
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    if fingerprint:

        class PinnedSSLObject(ssl.SSLObject):
            def do_handshake(self) -> None:
                super().do_handshake()
                if _fingerprint(self.getpeercert(True) or b"") != fingerprint:
                    raise ssl.SSLCertVerificationError(
                        "the certificate is not the one pinned at pairing"
                    )

        context.sslobject_class = PinnedSSLObject
    return context


def unreachable(target: str, err: aiohttp.ClientError) -> AtaConnectionError:
    """The error for a request that failed before or while it was sent."""
    if isinstance(err, aiohttp.ClientConnectorCertificateError):
        return AtaCertificateError(
            f"{target} shows a different certificate from the one pinned at pairing"
        )
    return AtaConnectionError(f"cannot reach {target}: {err}")


def _hub_identity_blocking(host: str, port: int, timeout: float) -> HubIdentity:
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            hub_ssl_context().wrap_socket(raw) as tls,
        ):
            der = tls.getpeercert(binary_form=True)
    except (OSError, ValueError) as err:  # ValueError: not a usable host name
        raise AtaConnectionError(f"cannot connect to {host}:{port}: {err}") from err
    if not der:
        raise AtaConnectionError(f"{host}:{port} sent no certificate")
    try:
        subject = x509.load_der_x509_certificate(der).subject
    except ValueError as err:
        raise AtaConnectionError(f"{host}:{port}: unreadable certificate") from err
    names = subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    if not names:
        raise AtaConnectionError("hub certificate has no common name")
    return HubIdentity(hub_id=str(names[0].value), fingerprint=_fingerprint(der))


async def read_hub_identity(
    host: str, port: int = CONTROL_PORT, timeout: float = 10
) -> HubIdentity:
    """The hub's ID and certificate fingerprint. Sends no credentials.

    The hub puts its ID in the certificate's common name. Anyone can make a
    certificate with that name, so only the fingerprint identifies a hub.

    asyncio hides the peer certificate when verification is off, so this
    uses a blocking socket in a worker thread.
    """
    return await asyncio.to_thread(_hub_identity_blocking, host, port, timeout)


async def read_hub_id(host: str, port: int = CONTROL_PORT, timeout: float = 10) -> str:
    """The hub ID from the certificate at `host`."""
    return (await read_hub_identity(host, port, timeout)).hub_id
