"""The hub's cryptography.

The control API uses AES-128-CBC keyed and seeded with MD5, and HMAC-SHA256
signatures. The SDK API uses AES-256-CBC with SHA-256 material and RSA-SHA512
signatures. The firmware dictates all of it, weak parts included.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

_ZERO_IV = bytes(16)


def _encrypt(key: bytes, iv: bytes, text: str) -> str:
    padder = PKCS7(128).padder()
    data = padder.update(text.encode()) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode()


def _decrypt(key: bytes, iv: bytes, b64: str) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return dec.update(base64.b64decode(b64)) + dec.finalize()


def _unpad(data: bytes) -> bytes:
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(data) + unpadder.finalize()


def _md5(text: str) -> bytes:
    return hashlib.md5(text.encode()).digest()  # noqa: S324  # hub protocol


def control_encrypt(secret: str, seed: str, text: str) -> str:
    """AES-128-CBC with key MD5(secret) and IV MD5(seed), base64 out."""
    return _encrypt(_md5(secret), _md5(seed), text)


def control_decrypt(secret: str, seed: str, b64: str) -> str:
    """Reverse of control_encrypt."""
    return _unpad(_decrypt(_md5(secret), _md5(seed), b64)).decode()


def sdk_encrypt(secret: str, seed: str, text: str) -> str:
    """AES-256-CBC with key SHA256(secret) and IV SHA256(seed)[:16]."""
    key = hashlib.sha256(secret.encode()).digest()
    iv = hashlib.sha256(seed.encode()).digest()[:16]
    return _encrypt(key, iv, text)


def sdk_decrypt_tail(secret: str, b64: str) -> str:
    """Decrypt a hub SDK reply whose IV the hub never sends.

    With a zero IV only the first 16-byte block comes out wrong (CBC chains
    later blocks off the previous ciphertext), so that block is dropped and
    the rest is returned.
    """
    key = hashlib.sha256(secret.encode()).digest()
    data = _decrypt(key, _ZERO_IV, b64)
    pad = data[-1] if data else 0
    if 1 <= pad <= 16:
        data = data[:-pad]
    return data[16:].decode("utf-8", errors="replace")


def hmac_b64(key: str, message: str) -> str:
    """base64(HMAC-SHA256(key, message))."""
    digest = hmac.new(key.encode(), message.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def rsa_sign_b64(private_der_b64: str, message: str) -> str:
    """base64(RSA PKCS#1 v1.5 SHA-512) with a base64 PKCS#8 DER private key."""
    key = serialization.load_der_private_key(
        base64.b64decode(private_der_b64), password=None
    )
    if not isinstance(key, rsa.RSAPrivateKey):
        raise TypeError("not an RSA private key")
    signature = key.sign(message.encode(), padding.PKCS1v15(), hashes.SHA512())
    return base64.b64encode(signature).decode()
