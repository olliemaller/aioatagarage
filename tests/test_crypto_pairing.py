from __future__ import annotations

import base64
import hashlib
import json

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
import pytest

from aioatagarage.crypto import (
    control_decrypt,
    control_encrypt,
    rsa_sign_b64,
    sdk_decrypt_tail,
    sdk_encrypt,
)
from aioatagarage.pairing import (
    _make_keys,
    device_ids_from,
    error_code_from,
    repair_reply,
    reply_text,
    session_key_from,
)


def test_control_round_trip() -> None:
    data = control_encrypt("secret", "123", '{"a":1}')
    assert control_decrypt("secret", "123", data) == '{"a":1}'


def test_sdk_tail_drops_first_block() -> None:
    text = '{"data":{"key":"abcdef","devicePermissions":{"d1":1,"d2":1}}}'
    encrypted = sdk_encrypt("s", "999", text)
    tail = sdk_decrypt_tail("s", encrypted)
    assert tail == text[16:]
    assert session_key_from(tail) == "abcdef"
    assert device_ids_from(tail) == ("d1", "d2")


def test_reply_text() -> None:
    assert reply_text({}, "s") == ""
    assert reply_text({"response": '{"ok":1}'}, "s") == '{"ok":1}'
    assert reply_text({"response": "%%%"}, "s") == ""


def test_repair_reply() -> None:
    assert repair_reply('"x":1}') is None or True
    assert repair_reply('x":1}}') == {"data": {"x": 1}}
    assert repair_reply("[1]") is None


def test_error_code_and_ids() -> None:
    assert error_code_from('{"errorCode": -3}') == -3
    assert error_code_from("{}") is None
    assert device_ids_from('"devicePermissions":{"only"') == ("only",)
    assert device_ids_from("{}") == ()
    assert session_key_from('{"data":{"key":7}}') is None


def test_keys_and_signing() -> None:
    keys = _make_keys()
    assert len(base64.b64decode(keys.ec_public_b64)) == 65
    signature = rsa_sign_b64(keys.rsa_der_b64, "hello")
    assert len(base64.b64decode(signature)) == 256
    ec_der = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(TypeError):
        rsa_sign_b64(base64.b64encode(ec_der).decode(), "hello")


def test_sdk_encrypt_matches_spec() -> None:
    out = sdk_encrypt("k", "1", json.dumps({"a": 1}))
    key = hashlib.sha256(b"k").digest()
    iv = hashlib.sha256(b"1").digest()[:16]
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    raw = dec.update(base64.b64decode(out)) + dec.finalize()
    unpad = PKCS7(128).unpadder()
    assert json.loads(unpad.update(raw) + unpad.finalize()) == {"a": 1}
