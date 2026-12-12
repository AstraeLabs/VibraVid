# 11.12.26

from __future__ import annotations

import ast
import base64
import hashlib
import json
import logging
import os
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from VibraVid.utils import config_manager
from VibraVid.utils.http_client import create_client, get_userAgent

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://vidfast.vc"

_RESERVED_CONST_TOKENS = {
    "clientPublic",
    "requestId",
    "AbortError",
    "toLowerCase",
    "faststream-headers",
    "faststream-mode",
    "playbackUrl",
    "playbackHeaders",
    "playbackEngine",
    "playbackMp4",
    "playbackMode",
}
_FORBIDDEN_STREAM_HEADERS = {
    "host",
    "cookie",
    "connection",
    "content-length",
    "sec-fetch-mode",
    "sec-fetch-site",
    "sec-fetch-dest",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
}

_STRING_KEY_FORMULAS = (
    lambda m, r, a: (m[(r + a) & 3] + (17 * r + 29 * a)) & 0xFFFF,
    lambda m, r, a: (m[(r + a) & 3] + (13 * r + 7 * a)) & 0xFFFF,
    lambda m, r, a: (m[(r + a) & 3] + (r + a)) & 0xFFFF,
    lambda m, r, a: (m[(r + a) & 3] ^ (97 * r) ^ (13 * a)) & 0xFFFF,
    lambda m, r, a: ((3 * m[(r + a) & 3]) ^ (11 * r) ^ (19 * a)) & 0xFFFF,
)


@dataclass
class VidFastStream:
    url: str
    headers: dict[str, str]
    server_name: str
    server_description: str = ""
    is_mp4: bool = False
    subtitles: list[dict] = field(default_factory=list)
    title: str | None = None
    tmdb_id: int | None = None
    poster: str | None = None
    backdrop: str | None = None


def get_base_url() -> str:
    """Resolve the current VidFast base URL from Conf/domains.json."""
    try:
        url = config_manager.domain.get("vidfast", "full_url", default=None)
        if url:
            return str(url).strip().rstrip("/")
    except Exception:
        pass
    return DEFAULT_BASE_URL


def _b64u_enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_dec(value: str) -> bytes:
    pad = "=" * ((4 - len(value) % 4) % 4)
    return base64.urlsafe_b64decode(value + pad)


def _canonical_json(obj) -> str:
    """Deterministic JSON serialization matching VidFast V3 client canonicalization."""
    if isinstance(obj, list):
        return "[" + ",".join(_canonical_json(x) for x in obj) + "]"
    if isinstance(obj, dict):
        parts = [
            f"{json.dumps(k, ensure_ascii=False)}:{_canonical_json(obj[k])}"
            for k in sorted(obj.keys())
        ]
        return "{" + ",".join(parts) + "}"
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _read_varuint(buf: bytes, off: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[off]
        off += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, off
        shift += 7


def _parse_vfm3(raw: bytes) -> dict:
    """Parse VidFast V3 protection manifest (`VFM3`)."""
    if len(raw) < 128 or raw[:4] != b"VFM3":
        raise ValueError("Invalid VFM3 protection manifest header")
    ver, hlen, total_len, variant, abi, n_sec, n_ent, _u1, _c_abi, _r_abi, _b_abi = struct.unpack_from(
        "<HHIBBHHHIII", raw, 4
    )
    if hlen != 128 or total_len != len(raw):
        raise ValueError(f"Malformed VFM3 manifest (hlen={hlen}, total={total_len}, actual={len(raw)})")

    off = 4 + struct.calcsize("<HHIBBHHHIII")
    build_id = raw[off : off + 32]
    off += 32
    pkg_id = raw[off : off + 16]
    off += 16
    off += 32  # keySetHash
    sec_off, _ent_off, _sig_off, _sig_len, _pad = struct.unpack_from("<IIIHH", raw, off)
    off = sec_off

    sections: list[dict] = []
    for _ in range(n_sec):
        sid, stype, region, _flags, plain_len, cipher_len, _items, _lim = struct.unpack_from("<IBBHIIII", raw, off)
        off += 24
        nonce = raw[off : off + 12]
        off += 12
        digest = raw[off : off + 32]
        off += 32
        file_id, _deps, _zero = struct.unpack_from("<III", raw, off)
        off += 12
        sections.append(
            {
                "id": sid,
                "type": stype,
                "region": region,
                "plain_len": plain_len,
                "cipher_len": cipher_len,
                "nonce": nonce,
                "digest": digest,
                "file_id": file_id,
            }
        )

    return {
        "version": ver,
        "variant": variant,
        "abi": abi,
        "build_id": build_id,
        "pkg_id": pkg_id,
        "sections": sections,
    }


def _parse_vmc3(raw: bytes) -> list:
    """Parse VidFast V3 VM constants section (`VMC3`)."""
    if len(raw) < 12 or raw[:4] != b"VMC3":
        raise ValueError("Invalid VMC3 constants section header")
    _ver, hlen, count = struct.unpack_from("<HHI", raw, 4)
    if hlen != 12:
        raise ValueError(f"Unexpected VMC3 header length: {hlen}")
    off = 12
    out: list = []
    for _ in range(count):
        tag = raw[off]
        off += 1
        if tag == 0:
            out.append(None)
        elif tag == 1:
            out.append(None)
        elif tag == 2:
            out.append(False)
        elif tag == 3:
            out.append(True)
        elif tag == 4:
            out.append(struct.unpack_from("<d", raw, off)[0])
            off += 8
        elif tag in (5, 6):
            ln, off = _read_varuint(raw, off)
            s = raw[off : off + ln].decode("utf-8")
            off += ln
            out.append(int(s) if tag == 5 else s)
        elif tag == 7:
            ln, off = _read_varuint(raw, off)
            s = raw[off : off + 2 * ln].decode("utf-16-le")
            off += 2 * ln
            out.append(s)
        else:
            raise ValueError(f"Unknown VMC3 constant tag: {tag}")
    return out


def _find_endpoint_in_consts(consts: list) -> str:
    """Locate the opaque VidFast API endpoint token inside decoded VMC3 constants."""
    cands = [
        c
        for c in consts
        if isinstance(c, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{8,20}", c)
        and c not in _RESERVED_CONST_TOKENS
        and not c.startswith(("accelerated_", "sec-", "accept-", "cache-"))
        and any(ch.isdigit() for ch in c)
        and any(ch.isupper() for ch in c)
        and any(ch.islower() for ch in c)
    ]
    if not cands:
        raise RuntimeError("Could not locate VidFast API endpoint token in VMC3 constants")
    return cands[0]


def _decode_string_table(r_arr: list[list[int]], material: list[int], decoder_snippet: str = "") -> list[str]:
    """Decode an artifact's obfuscated string table using `material`."""
    for fn in _STRING_KEY_FORMULAS:
        cand = [
            "".join(chr(val ^ fn(material, ri, ai)) for ai, val in enumerate(row))
            for ri, row in enumerate(r_arr)
        ]
        if any(s.startswith("/n/") for s in cand) and "X-Csrf-Token" in cand:
            return cand

    # Dynamic fallback: parse linear/XOR formula directly from JS snippet if constants changed
    m_lin = re.search(
        r"(\d+)\s*\*\s*\w+\[\w+\+\w+&3\]\s*\^\s*(\d+)\s*\*\s*\w+\s*\^\s*(\d+)\s*\*\s*\w+",
        decoder_snippet,
    )
    if m_lin:
        c0, c1, c2 = int(m_lin.group(1)), int(m_lin.group(2)), int(m_lin.group(3))
        cand = [
            "".join(chr(val ^ (((c0 * material[(ri + ai) & 3]) ^ (c1 * ri) ^ (c2 * ai)) & 0xFFFF)) for ai, val in enumerate(row))
            for ri, row in enumerate(r_arr)
        ]
        if any(s.startswith("/n/") for s in cand):
            return cand

    m_add = re.search(
        r"\w+\[\w+\+\w+&3\]\s*\+\s*\(\s*(\d+)\s*\*\s*\w+\s*\+\s*(\d+)\s*\*\s*\w+\s*\)",
        decoder_snippet,
    )
    if m_add:
        c1, c2 = int(m_add.group(1)), int(m_add.group(2))
        cand = [
            "".join(chr(val ^ ((material[(ri + ai) & 3] + (c1 * ri + c2 * ai)) & 0xFFFF)) for ai, val in enumerate(row))
            for ri, row in enumerate(r_arr)
        ]
        if any(s.startswith("/n/") for s in cand):
            return cand

    raise RuntimeError("Could not decode VidFast artifact string table")


def _clean_stream_url_and_headers(raw_url: str, base_url: str, user_agent: str, no_referrer: bool = False) -> tuple[str, dict[str, str]]:
    """Strip VidFast's `faststream-headers` / `faststream-mode` query params and assemble HTTP headers."""
    extra_headers: dict[str, str] = {}
    clean_url = raw_url
    try:
        parsed = urlparse(raw_url)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        raw_hdrs = qs.pop("faststream-headers", None)
        qs.pop("faststream-mode", None)
        if raw_hdrs:
            decoded = json.loads(raw_hdrs[0])
            if isinstance(decoded, dict):
                for k, v in decoded.items():
                    if k and isinstance(v, str) and k.lower() not in _FORBIDDEN_STREAM_HEADERS:
                        extra_headers[k] = v
        clean_url = urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))
    except Exception as exc:
        logger.debug(f"[VidFast] Could not parse faststream query params: {exc}")

    headers: dict[str, str] = {"User-Agent": user_agent}
    if not no_referrer:
        headers["Referer"] = f"{base_url}/"
        headers["Origin"] = base_url
    for k, v in extra_headers.items():
        headers[k] = v
    return clean_url, headers


def _extract_subtitles(tracks: list | None) -> list[dict]:
    """Convert VidFast subtitle tracks into VibraVid `other_tracks` format."""
    subs: list[dict] = []
    for tr in tracks or []:
        if not isinstance(tr, dict):
            continue
        kind = str(tr.get("kind") or "captions").strip().lower()
        if kind in ("thumbnails", "metadata", "chapters"):
            continue
        sub_url = str(tr.get("file") or tr.get("url") or tr.get("src") or "").strip()
        if not sub_url or not sub_url.startswith(("http://", "https://")):
            continue
        label = str(tr.get("label") or tr.get("name") or tr.get("language") or "Subtitle").strip()
        lang = str(tr.get("srclang") or tr.get("language") or tr.get("lang") or label or "und").strip()
        fmt = "vtt"
        low_url = sub_url.lower().split("?", 1)[0]
        if low_url.endswith(".srt"):
            fmt = "srt"
        elif low_url.endswith(".ass") or low_url.endswith(".ssa"):
            fmt = "ass"
        subs.append(
            {
                "type": "subtitle",
                "url": sub_url,
                "language": lang,
                "name": label,
                "format": fmt,
            }
        )
    return subs


class VidFastClient:
    """Pure-Python VidFast V3 client with dynamic build/artifact discovery and caching."""

    def __init__(self, base_url: str | None = None):
        self.base_url = (base_url or get_base_url()).rstrip("/")
        self.user_agent = get_userAgent()
        self._lock = threading.Lock()
        self._chunk_hash_cache: dict[str, dict[str, str]] = {}
        self._artifact_chunk_cache: dict[str, str] = {}
        self._artifact_js_cache: dict[str, str] = {}
        self._vfm_cache: dict[str, dict] = {}
        self._ep_cache: dict[tuple[str, int], str] = {}
        self._sign_priv = ec.generate_private_key(ec.SECP256R1())
        self._sign_pub_b64 = _b64u_enc(
            self._sign_priv.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
            )
        )

    def _http_headers(self, referer: str | None = None) -> dict[str, str]:
        hdrs = {
            "User-Agent": self.user_agent,
            "Accept-Language": "en-US,en;q=0.9,it;q=0.8",
        }
        if referer:
            hdrs["Referer"] = referer
            hdrs["Origin"] = self.base_url
        return hdrs

    def fetch_embed_html(self, media_type: str, media_id: str, season: int | None = None, episode: int | None = None) -> tuple[str, str]:
        """Fetch VidFast embed page HTML and return `(page_url, html)`."""
        if media_type == "tv":
            if season is None or episode is None:
                raise ValueError("TV embed requires season and episode")
            page_url = f"{self.base_url}/tv/{media_id}/{int(season)}/{int(episode)}"
        else:
            page_url = f"{self.base_url}/movie/{media_id}"

        with create_client(headers=self._http_headers()) as client:
            resp = client.get(page_url, timeout=20)
        resp.raise_for_status()
        return page_url, resp.text

    def parse_embed_metadata(self, html: str) -> dict:
        """Extract basic title/id/artwork fields embedded in the Next.js flight payload."""
        out: dict = {}
        m_title = re.search(r'\\?"title\\?"\s*:\s*\\?"([^"\\]+)\\?"', html)
        if m_title:
            out["title"] = m_title.group(1)
        m_tmdb = re.search(r'\\?"tmdbId\\?"\s*:\s*(\d+)', html)
        if m_tmdb:
            out["tmdb_id"] = int(m_tmdb.group(1))
        m_poster = re.search(r'\\?"poster\\?"\s*:\s*\\?"([^"\\]+)\\?"', html)
        if m_poster:
            out["poster"] = m_poster.group(1)
        m_back = re.search(r'\\?"backdrop\\?"\s*:\s*\\?"([^"\\]+)\\?"', html)
        if m_back:
            out["backdrop"] = m_back.group(1)
        return out

    def _resolve_artifact_js(self, client, html: str, artifact: str) -> str:
        with self._lock:
            cached_js = self._artifact_js_cache.get(artifact)
            if cached_js:
                return cached_js

        m_wp = re.search(r"/_next/static/chunks/webpack-[0-9a-f]+\.js", html)
        if not m_wp:
            raise RuntimeError("Could not locate Next.js webpack runtime chunk on VidFast page")
        wp_path = m_wp.group(0)

        with self._lock:
            chunk_hashes = self._chunk_hash_cache.get(wp_path)
        if chunk_hashes is None:
            wp_resp = client.get(self.base_url + wp_path, timeout=20)
            wp_resp.raise_for_status()
            chunk_hashes = dict(re.findall(r'(\d+)\s*:\s*"([0-9a-f]{10,})"', wp_resp.text))
            with self._lock:
                self._chunk_hash_cache[wp_path] = chunk_hashes

        with self._lock:
            chunk_id = self._artifact_chunk_cache.get(artifact)

        if not chunk_id:
            scripts = list(dict.fromkeys(re.findall(r"/_next/static/chunks/[^\"'\\<>]+\.js", html)))
            for sc in scripts:
                if any(skip in sc for skip in ("webpack", "polyfills", "4bd1b696", "255-", "main-app", "layout-")):
                    continue
                sc_resp = client.get(self.base_url + sc, timeout=20)
                if sc_resp.status_code != 200:
                    continue
                if artifact in sc_resp.text:
                    # Cache all artifact -> chunk_id entries from this loader chunk at once
                    for m_entry in re.finditer(
                        r'["\']?([A-Za-z0-9_-]{18,30})["\']?\s*:\s*\([^)]*\)\s*\(\(\)=>Promise\.all\(\[[^\]]*r\.e\((\d+)\)\]\)\.then',
                        sc_resp.text,
                    ):
                        with self._lock:
                            self._artifact_chunk_cache[m_entry.group(1)] = m_entry.group(2)
                    m_cid = re.search(re.escape(artifact) + r"[^}]*?r\.e\((\d+)\)\]\)\.then", sc_resp.text)
                    if m_cid:
                        chunk_id = m_cid.group(1)
                        with self._lock:
                            self._artifact_chunk_cache[artifact] = chunk_id
                        break

        if not chunk_id or chunk_id not in chunk_hashes:
            raise RuntimeError(f"Could not resolve chunk for VidFast artifact '{artifact}'")

        chunk_url = f"{self.base_url}/_next/static/chunks/{chunk_id}.{chunk_hashes[chunk_id]}.js"
        art_resp = client.get(chunk_url, timeout=30)
        art_resp.raise_for_status()
        art_js = art_resp.text
        with self._lock:
            self._artifact_js_cache[artifact] = art_js
        return art_js

    def _extract_config(self, client, html: str) -> dict:
        m_art = re.search(r'\\?"artifact\\?"\s*:\s*\\?"([^"\\]+)\\?"', html)
        m_en = re.search(r'\\?"en\\?"\s*:\s*\\?"([^"\\]+)\\?"', html)
        m_mat = re.search(r'\\?"material\\?"\s*:\s*\[(\d+,\d+,\d+,\d+)\]', html)
        if not (m_art and m_en and m_mat):
            raise RuntimeError("VidFast page did not include expected flight parameters (artifact/en/material)")

        artifact = m_art.group(1)
        en = m_en.group(1)
        material = [int(x) for x in m_mat.group(1).split(",")]

        art_js = self._resolve_artifact_js(client, html, artifact)

        mu_pos = art_js.find(".MU)(")
        if mu_pos < 0:
            raise RuntimeError("Could not locate VidFast protection transport initializer (.MU)")
        arr_end = art_js.rfind("]];function", 0, mu_pos)
        if arr_end < 0:
            raise RuntimeError("Could not locate VidFast string table array")
        arr_start = art_js.rfind("[[", 0, arr_end)
        r_arr = ast.literal_eval(art_js[arr_start : arr_end + 2])
        strs = _decode_string_table(r_arr, material, art_js[arr_end : mu_pos])

        api_path = next(s for s in strs if s.startswith("/n/"))
        manifest_path = next(s for s in strs if s.startswith("/_protection/v3/") and s.endswith("/manifest.vfm"))
        manifest_sha = next(s for s in strs if re.fullmatch(r"[0-9a-f]{64}", s))

        after_f = art_js[arr_end : mu_pos + 600]
        m_a = re.search(
            r"let \w+=\[\{\[\w+\(\)\[(\d+)\]\]:\w+\(\)\[(\d+)\],\[\w+\(\)\[(\d+)\]\]:\w+\(\)\[(\d+)\],"
            r"\[\w+\(\)\[(\d+)\]\]:\w+\(\)\[(\d+)\],\[\w+\(\)\[(\d+)\]\]:\w+\(\)\[(\d+)\]\}",
            after_f,
        )
        if not m_a:
            raise RuntimeError("Could not extract server EC public JWK from VidFast artifact")
        g = [int(x) for x in m_a.groups()]
        server_pub_jwk = {
            strs[g[0]]: strs[g[1]],
            strs[g[2]]: strs[g[3]],
            strs[g[4]]: strs[g[5]],
            strs[g[6]]: strs[g[7]],
        }

        m_mu = re.search(
            r"\.MU\)\(\[\w+\(\)\[(\d+)\],\w+\(\)\[(\d+)\],\w+,\w+\(\)\[(\d+)\],\w+\(\)\[(\d+)\],"
            r"\w+\(\)\[(\d+)\],\{\[\w+\(\)\[(\d+)\]\]:\w+\(\)\[(\d+)\]\},"
            r"\[\w+\(\)\[(\d+)\],\w+\(\)\[(\d+)\],\w+\(\)\[(\d+)\]\]",
            after_f,
        )
        if not m_mu:
            raise RuntimeError("Could not extract VidFast transport config from .MU() call")
        mg = [int(x) for x in m_mu.groups()]
        binding = strs[mg[0]]
        build_id = strs[mg[1]]
        csrf_hdr = strs[mg[5]]
        csrf_val = strs[mg[6]]
        ep_vm_key = strs[mg[7]]

        m_rx = re.search(
            r"\.RX\)\(\[null,1,\w+\(\)\[\d+\],(?:0x[0-9a-fA-F]+|\d+),\w+\(\)\[\d+\],\w+\(\)\[\d+\],\w+\(\)\[(\d+)\]",
            art_js[mu_pos : mu_pos + 12000],
        )
        if not m_rx:
            raise RuntimeError("Could not extract VidFast packageId from .RX() call")
        package_id = strs[int(m_rx.group(1))]

        return {
            "artifact": artifact,
            "en": en,
            "material": material,
            "binding": binding,
            "build_id": build_id,
            "api_path": api_path,
            "csrf_hdr": csrf_hdr,
            "csrf_val": csrf_val,
            "ep_vm_key": ep_vm_key,
            "manifest_path": manifest_path,
            "manifest_sha": manifest_sha,
            "package_id": package_id,
            "server_pub_jwk": server_pub_jwk,
        }

    def _call_encrypted(self, client, cfg: dict, endpoint: str, purpose: str, body_fields: dict, referer: str) -> dict | list:
        ecdh_priv = ec.generate_private_key(ec.SECP256R1())
        ecdh_pub_raw = ecdh_priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )

        payload_obj = dict(body_fields)
        payload_obj["clientPublic"] = _b64u_enc(ecdh_pub_raw)
        payload_obj.setdefault("nonce", _b64u_enc(os.urandom(16)))
        payload_obj.setdefault("requestId", _b64u_enc(os.urandom(16)))
        payload_obj["signingPublic"] = self._sign_pub_b64

        to_sign = _canonical_json(payload_obj)
        der_sig = self._sign_priv.sign(to_sign.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
        r_sig, s_sig = decode_dss_signature(der_sig)
        raw_sig = r_sig.to_bytes(32, "big") + s_sig.to_bytes(32, "big")

        signed_obj = dict(payload_obj)
        signed_obj["proof"] = _b64u_enc(raw_sig)
        req_body = _canonical_json(signed_obj)

        url = f"{self.base_url}{cfg['api_path']}/{endpoint}"
        headers = {
            **self._http_headers(referer=referer),
            "Content-Type": "application/json",
            cfg["csrf_hdr"]: cfg["csrf_val"],
        }

        resp = None
        for attempt in range(3):
            resp = client.post(url, data=req_body.encode("utf-8"), headers=headers, timeout=20)
            if resp.status_code != 425 or attempt == 2:
                break
            time.sleep(0.1 * (attempt + 1))

        if resp.status_code != 200:
            raise RuntimeError(f"VidFast API '{purpose}' ({endpoint}) failed: HTTP {resp.status_code}")

        data = resp.json()
        hdr = data["header"]
        req_hash = _b64u_enc(hashlib.sha256(req_body.encode("utf-8")).digest())
        if hdr.get("request") != req_hash:
            raise RuntimeError("VidFast response request-hash mismatch")

        x_int = int.from_bytes(_b64u_dec(cfg["server_pub_jwk"]["x"]), "big")
        y_int = int.from_bytes(_b64u_dec(cfg["server_pub_jwk"]["y"]), "big")
        srv_pub = ec.EllipticCurvePublicNumbers(x_int, y_int, ec.SECP256R1()).public_key()
        shared = ecdh_priv.exchange(ec.ECDH(), srv_pub)

        info = f"vidfast/response/v3/{cfg['build_id']}/{cfg['binding']}/{purpose}/{req_hash}".encode()
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=_b64u_dec(hdr["salt"]),
            info=info,
        ).derive(shared)

        pt = AESGCM(aes_key).decrypt(
            _b64u_dec(hdr["nonce"]),
            _b64u_dec(data["cipher"]),
            _canonical_json(hdr).encode("utf-8"),
        )
        return json.loads(pt.decode("utf-8"))

    def _get_vfm(self, client, cfg: dict) -> dict:
        key = cfg["manifest_sha"]
        with self._lock:
            cached = self._vfm_cache.get(key)
            if cached:
                return cached
        resp = client.get(self.base_url + cfg["manifest_path"], timeout=20)
        resp.raise_for_status()
        raw = resp.content
        if hashlib.sha256(raw).hexdigest() != key:
            raise RuntimeError("VidFast protection manifest SHA-256 mismatch")
        vfm = _parse_vfm3(raw)
        with self._lock:
            self._vfm_cache[key] = vfm
        return vfm

    def _get_region_endpoint(self, client, cfg: dict, region: int, token: str, referer: str) -> str:
        cache_key = (cfg["build_id"], region)
        with self._lock:
            cached = self._ep_cache.get(cache_key)
            if cached:
                return cached

        vfm = self._get_vfm(client, cfg)
        vmk = self._call_encrypted(
            client,
            cfg,
            cfg["ep_vm_key"],
            "vm-key",
            {
                "token": token,
                "entrypoint": region,
                "manifest": cfg["manifest_sha"],
                "packageId": cfg["package_id"],
            },
            referer=referer,
        )
        key_map = {k["id"]: _b64u_dec(k["key"]) for k in vmk["keys"]}
        base_dir = cfg["manifest_path"].rsplit("/", 1)[0] + "/"

        for sec in vfm["sections"]:
            if sec["region"] == region and sec["type"] == 2:
                sec_url = f"{self.base_url}{base_dir}section-{sec['file_id']:04x}.vfs"
                sec_resp = client.get(sec_url, timeout=20)
                sec_resp.raise_for_status()
                vfs = sec_resp.content
                if len(vfs) < 96 or vfs[:4] != b"VFS3":
                    raise RuntimeError("Invalid VFS3 section file")
                aad = b"vidfast/vm/v3/section-aad\x00" + vfs[:96]
                pt = AESGCM(key_map[sec["id"]]).decrypt(sec["nonce"], vfs[96:], aad)
                consts = _parse_vmc3(pt)
                ep = _find_endpoint_in_consts(consts)
                with self._lock:
                    self._ep_cache[cache_key] = ep
                return ep

        raise RuntimeError(f"Could not find VMC3 constants section for region={region}")

    def _probe_stream(self, client, url: str, headers: dict[str, str], is_mp4: bool) -> bool:
        """Quick check that a resolved stream URL actually responds with media/HLS instead of 502/HTML."""
        try:
            if is_mp4:
                resp = client.head(url, headers=headers, timeout=10, allow_redirects=True)
                return resp.status_code in (200, 206)
            resp = client.get(url, headers=headers, timeout=12, allow_redirects=True)
            if resp.status_code != 200:
                return False
            ct = str(resp.headers.get("content-type") or "").lower()
            head = resp.text[:64].lstrip()
            if head.startswith("#EXTM3U") or "mpegurl" in ct:
                return True
            return False
        except Exception as exc:
            logger.debug(f"[VidFast] Stream probe failed for {url[:80]}: {exc}")
            return False

    def get_stream(
        self,
        media_type: str,
        media_id: str,
        season: int | None = None,
        episode: int | None = None,
        preferred_server: str | None = None,
    ) -> VidFastStream | None:
        """Resolve a working HLS/MP4 stream (and external subtitles, if any) from VidFast."""
        page_url, html = self.fetch_embed_html(media_type, media_id, season, episode)
        page_meta = self.parse_embed_metadata(html)

        with create_client(headers=self._http_headers()) as client:
            cfg = self._extract_config(client, html)
            ep_servers = self._get_region_endpoint(client, cfg, 1, cfg["en"], referer=page_url)

            srv_resp = self._call_encrypted(
                client,
                cfg,
                ep_servers,
                "servers",
                {"token": cfg["en"]},
                referer=page_url,
            )
            servers = (
                srv_resp
                if isinstance(srv_resp, list)
                else (srv_resp.get("servers") or srv_resp.get("data") or [])
            )
            servers = [sv for sv in servers if isinstance(sv, dict) and sv.get("data")]
            if not servers:
                logger.error(f"[VidFast] No servers returned for {page_url}")
                return None

            if preferred_server:
                wanted = preferred_server.strip().lower()
                matching = [sv for sv in servers if str(sv.get("name") or "").strip().lower() == wanted]
                others = [sv for sv in servers if sv not in matching]
                if matching:
                    servers = matching + others
                else:
                    logger.warning(
                        f"[VidFast] Preferred server '{preferred_server}' not found "
                        f"(available: {[sv.get('name') for sv in servers]}); falling back to default order"
                    )

            ep_fetch = self._get_region_endpoint(client, cfg, 2, servers[0]["data"], referer=page_url)

            fallback_stream: VidFastStream | None = None
            for sv in servers:
                sv_name = str(sv.get("name") or "unknown")
                sv_desc = str(sv.get("description") or "")
                try:
                    st = self._call_encrypted(
                        client,
                        cfg,
                        ep_fetch,
                        "fetch",
                        {"token": sv["data"]},
                        referer=page_url,
                    )
                except Exception as exc:
                    logger.debug(f"[VidFast] Server '{sv_name}' fetch failed: {exc}")
                    continue

                if not isinstance(st, dict):
                    continue
                raw_url = str(st.get("url") or st.get("stream") or "").strip()
                if not raw_url:
                    continue

                no_ref = bool(st.get("noReferrer"))
                clean_url, hdrs = _clean_stream_url_and_headers(raw_url, self.base_url, self.user_agent, no_referrer=no_ref)
                is_mp4 = bool(st.get("mp4")) or clean_url.lower().split("?", 1)[0].endswith(".mp4")
                subs = _extract_subtitles(st.get("tracks"))

                stream = VidFastStream(
                    url=clean_url,
                    headers=hdrs,
                    server_name=sv_name,
                    server_description=sv_desc,
                    is_mp4=is_mp4,
                    subtitles=subs,
                    title=st.get("title") or page_meta.get("title"),
                    tmdb_id=st.get("tmdbId") or page_meta.get("tmdb_id"),
                    poster=st.get("poster") or page_meta.get("poster"),
                    backdrop=st.get("backdrop") or page_meta.get("backdrop"),
                )

                if self._probe_stream(client, clean_url, hdrs, is_mp4):
                    logger.info(f"[VidFast] Selected server '{sv_name}' ({sv_desc}) -> {clean_url[:90]}")
                    return stream

                logger.debug(f"[VidFast] Server '{sv_name}' returned non-playable stream; trying next server")
                if fallback_stream is None:
                    fallback_stream = stream

            return fallback_stream


_client_instance: VidFastClient | None = None
_client_lock = threading.Lock()


def get_client() -> VidFastClient:
    global _client_instance
    with _client_lock:
        if _client_instance is None:
            _client_instance = VidFastClient()
        return _client_instance
