# 01.04.26

import base64
import gzip
import os
import re

try:
    from Cryptodome.Cipher import AES as _AES
    from Cryptodome.Util.Padding import unpad as _unpad

    _HAS_AES = True
except ImportError:
    _HAS_AES = False

_HEX32_RE = re.compile(r"^(?:0x)?([0-9a-fA-F]{32})$")
_B64_RE = re.compile(r"^[A-Za-z0-9+/_-]{22,24}={0,2}$")


def normalize_aes128_key(raw: bytes | str) -> bytes:
    """Validate and normalize an HLS AES-128 key to 16 raw bytes."""
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 16:
        return bytes(raw)

    try:
        text = raw.decode("utf-8").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
    except UnicodeDecodeError as exc:
        raise ValueError(f"Invalid AES-128 key length: {len(raw)} binary bytes (expected 16)") from exc

    m = _HEX32_RE.match(text)
    if m:
        return bytes.fromhex(m.group(1))

    if _B64_RE.match(text):
        padded = text + ("=" * ((4 - len(text) % 4) % 4))
        for alt in (None, b"-_"):
            try:
                decoded = base64.b64decode(padded, altchars=alt, validate=True)
                if len(decoded) == 16:
                    return decoded
            except Exception:
                pass

    raw_len = len(raw) if isinstance(raw, (bytes, bytearray)) else len(text)
    raise ValueError(f"Invalid AES-128 key (got {raw_len} bytes/chars, expected 16 raw bytes, 32 hex chars, or Base64)")


def decrypt_aes128(data: bytes, key_data: bytes, iv_hex: str | None, seg_num: int) -> bytes:
    """
    Decrypt one AES-128-CBC HLS segment in-process.

    *iv_hex* should be a 32-character lowercase hex string (the IV from the
    ``#EXT-X-KEY`` tag).  When ``None`` the segment sequence number is used
    as the IV per the HLS specification (RFC 8216 §5.2).

    Raises ``RuntimeError`` when PyCryptodome is not installed.
    """
    if not _HAS_AES:
        raise RuntimeError("PyCryptodome required for AES-128 decryption.\nInstall:  pip install pycryptodome")

    key_bytes = normalize_aes128_key(key_data)
    iv_bytes = bytes.fromhex(iv_hex) if iv_hex else seg_num.to_bytes(16, "big")
    cipher = _AES.new(key_bytes, _AES.MODE_CBC, iv_bytes)
    try:
        return _unpad(cipher.decrypt(data), _AES.block_size)
    except Exception:
        # Return raw decrypted bytes if un-padding fails (e.g. no padding in stream)
        return cipher.decrypt(data)


def decrypt_aes128_file(input_path: str | os.PathLike, output_path: str | os.PathLike, key_data: bytes, iv_hex: str | None, seg_num: int) -> None:
    """Decrypt one AES-128-CBC HLS segment file on disk, writing the plaintext to *output_path*."""
    with open(input_path, "rb") as fh:
        data = fh.read()

    # Some CDNs (e.g. vixcloud) serve segments with Content-Encoding gzip that the downloader stores as-is: the ciphertext is inside the gzip stream.
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except Exception:
            pass

    decrypted = decrypt_aes128(data, key_data, iv_hex, seg_num)

    with open(output_path, "wb") as fh:
        fh.write(decrypted)