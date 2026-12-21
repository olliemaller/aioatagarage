"""TLS for the hub's self-signed, old-cipher endpoint."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl

from cryptography import x509

from .const import CONTROL_PORT
from .exceptions import AtaConnectionError


def hub_ssl_context() -> ssl.SSLContext:
    """An SSL context that can talk to the hub at all.

    The hub's certificate is signed by the maker's private CA and it only
    offers TLS 1.2 with ECDHE-RSA-AES256-SHA, so verification is off and the
    security level is lowered. Requests are still encrypted and signed by the
    protocol's own layer.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with contextlib.suppress(AttributeError, ValueError):
        context.minimum_version = ssl.TLSVersion.TLSv1
    with contextlib.suppress(ssl.SSLError):
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    return context


def _hub_id_blocking(host: str, port: int, timeout: float) -> str:
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            hub_ssl_context().wrap_socket(raw) as tls,
        ):
            der = tls.getpeercert(binary_form=True)
    except OSError as err:
        raise AtaConnectionError(f"cannot connect to {host}:{port}: {err}") from err
    if not der:
        raise AtaConnectionError(f"{host}:{port} sent no certificate")
    names = x509.load_der_x509_certificate(der).subject.get_attributes_for_oid(
        x509.NameOID.COMMON_NAME
    )
    if not names:
        raise AtaConnectionError("hub certificate has no common name")
    return str(names[0].value)


async def read_hub_id(host: str, port: int = CONTROL_PORT, timeout: float = 10) -> str:
    """The hub ID, which the hub puts in its certificate's common name.

    asyncio hides the peer certificate when verification is off, so this
    uses a blocking socket in a worker thread.
    """
    return await asyncio.to_thread(_hub_id_blocking, host, port, timeout)
