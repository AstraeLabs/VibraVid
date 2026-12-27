import base64

import pytest

from VibraVid.core.decryptor._segment_crypto import normalize_aes128_key


def test_normalize_aes128_key_raw_bytes():
    raw = bytes(range(16))
    assert normalize_aes128_key(raw) == raw


def test_normalize_aes128_key_hex_text():
    raw = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert normalize_aes128_key(b"00112233445566778899aabbccddeeff\n") == raw
    assert normalize_aes128_key("0x00112233445566778899AABBCCDDEEFF") == raw


def test_normalize_aes128_key_base64_padded_and_unpadded():
    raw = bytes.fromhex("deadbeef0102030405060708cafebabe")
    b64 = base64.b64encode(raw).decode("ascii")
    assert normalize_aes128_key(b64.encode("ascii")) == raw
    assert normalize_aes128_key(b64.rstrip("=").encode("ascii")) == raw
    b64_url = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    assert normalize_aes128_key(b64_url) == raw


def test_normalize_aes128_key_rejects_invalid():
    with pytest.raises(ValueError, match="Invalid AES-128 key"):
        normalize_aes128_key(b"<html>403 Forbidden</html>")
    with pytest.raises(ValueError, match="Invalid AES-128 key"):
        normalize_aes128_key(b"\x01\x02\x03\x04\x05")
    with pytest.raises(ValueError, match="Invalid AES-128 key"):
        normalize_aes128_key(b"\xff" * 32)
