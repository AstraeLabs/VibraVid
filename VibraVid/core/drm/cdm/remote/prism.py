# 20.12.26

from __future__ import annotations

import base64
import logging
import secrets

import requests

from VibraVid.core.drm.cdm.remote.remote_cdm_api import InvalidSession, Key

logger = logging.getLogger("VibraVid.Prism")
_PR_MARKERS = {"pr", "playready", "sl2k", "sl2", "sl2000", "edge"}
_FP_MARKERS = {"fr", "fp", "fairplay", "fps", "mac", "safari"}


class FairPlayKey(Key):
    def __init__(self, kid: str, key: str | bytes, iv: str | bytes, type_: str = "CONTENT"):
        super().__init__(kid, key, type_=type_)
        self.iv: bytes = bytes.fromhex(iv) if isinstance(iv, str) else bytes(iv)


def _is_fairplay_cfg(cfg: dict) -> bool:
    for key in ("system", "backend", "scheme", "device_type"):
        val = str(cfg.get(key) or "").strip().lower()
        if val in _FP_MARKERS:
            return True
    cid = str(cfg.get("id") or "").strip().lower()
    return cid in _FP_MARKERS or cid.endswith("_safari") or cid.endswith("_fp") or cid.endswith("_fr")


def _is_playready_cfg(cfg: dict) -> bool:
    for key in ("system", "backend", "scheme", "device_type"):
        val = str(cfg.get(key) or "").strip().lower()
        if val in _PR_MARKERS or val.startswith("sl"):
            return True
    cid = str(cfg.get("id") or "").strip().lower()
    return cid.endswith("_edge") or cid.endswith("_sl2k")


def _to_b64(data: bytes | bytearray | str) -> str:
    if isinstance(data, (bytes, bytearray)):
        return base64.b64encode(bytes(data)).decode("ascii")
    if isinstance(data, str):
        return data.strip().replace("\n", "").replace(" ", "")
    raise TypeError(f"Prism CDM: unsupported binary payload type: {type(data)!r}")


def _pssh_to_bytes(pssh_or_wrm) -> bytes:
    if isinstance(pssh_or_wrm, (bytes, bytearray)):
        return bytes(pssh_or_wrm)

    dumps = getattr(pssh_or_wrm, "dumps", None)
    if callable(dumps):
        dumped = dumps()
        if isinstance(dumped, (bytes, bytearray)):
            return bytes(dumped)
        if isinstance(dumped, str):
            s = dumped.strip()
            return s.encode("utf-8") if s.startswith("<") else base64.b64decode(s)

    if isinstance(pssh_or_wrm, str):
        s = pssh_or_wrm.strip()
        return s.encode("utf-8") if s.startswith("<") else base64.b64decode(s)

    raise TypeError(f"Prism CDM: unsupported pssh type: {type(pssh_or_wrm)!r}")


class PrismCdm:
    def __init__(
        self,
        host: str,
        secret: str = "",
        backend: str | None = None,
        scheme: str | None = None,
        use_cache: bool = True,
        **_ignored,
    ):
        host = str(host or "").strip().rstrip("/")
        if not host:
            raise ValueError("Prism CDM: 'host' is required")

        self.host = host
        self.secret = str(secret or "").strip()
        self._backend = str(backend).strip().lower() if backend else None
        self._scheme = str(scheme).strip().lower() if scheme else None
        self._use_cache = bool(use_cache)
        self._is_playready = (
            (self._backend in _PR_MARKERS)
            or (self._scheme is not None and (self._scheme in _PR_MARKERS or self._scheme.startswith("sl")))
        )
        if self._is_playready:
            self._backend = "win"
            self._scheme = "sl2k"

        self._http = requests.Session()
        if self.secret:
            self._http.headers["X-API-Key"] = self.secret

        self._sessions: dict[bytes, str | None] = {}
        self._pending_cert: dict[bytes, tuple[bool, str | None]] = {}
        self._pssh_b64: dict[bytes, str | None] = {}
        self._cached_keys: dict[bytes, list[Key]] = {}

    def open(self) -> bytes:
        session_id = secrets.token_bytes(16)
        self._sessions[session_id] = None
        self._pending_cert[session_id] = (False, None)
        self._pssh_b64[session_id] = None
        self._cached_keys[session_id] = []
        return session_id

    def close(self, session_id: bytes) -> None:
        self._sessions.pop(session_id, None)
        self._pending_cert.pop(session_id, None)
        self._pssh_b64.pop(session_id, None)
        self._cached_keys.pop(session_id, None)

    def set_pssh_b64(self, pssh_b64: str | None, session_id: bytes) -> None:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism CDM: invalid session ID: {session_id.hex()}")
        self._pssh_b64[session_id] = str(pssh_b64).strip() if pssh_b64 else None

    def set_service_certificate(self, session_id: bytes, certificate) -> None:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism CDM: invalid session ID: {session_id.hex()}")

        cert_b64 = None
        if certificate:
            if isinstance(certificate, str):
                cert_b64 = certificate.strip().replace("\n", "").replace(" ", "")
            elif isinstance(certificate, (bytes, bytearray)):
                cert_b64 = base64.b64encode(certificate).decode("utf-8")

        # Queued locally and attached to the next /challenge call.
        self._pending_cert[session_id] = (True, cert_b64)

    def get_license_challenge(
        self, session_id: bytes, pssh_or_wrm, *_args, ask_cache: bool | None = None, **_kwargs
    ) -> bytes:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism CDM: invalid session ID: {session_id.hex()}")

        self._cached_keys[session_id] = []
        pssh_override = self._pssh_b64.get(session_id) if self._is_playready else None
        if pssh_override:
            pssh_b64 = pssh_override
        else:
            pssh_b64 = base64.b64encode(_pssh_to_bytes(pssh_or_wrm)).decode("utf-8")

        payload: dict = {"pssh": pssh_b64}
        use_cache = self._use_cache if ask_cache is None else bool(ask_cache)
        if use_cache:
            payload["use_cache"] = True

        remote_sid = None if self._is_playready else self._sessions[session_id]
        if remote_sid:
            payload["session_id"] = remote_sid
        elif self._backend or self._scheme:
            if self._backend:
                payload["system"] = self._backend
            if self._scheme:
                payload["scheme"] = self._scheme

        has_cert, cert_b64 = self._pending_cert.get(session_id, (False, None))
        if not self._is_playready:
            if has_cert:
                payload["certificate"] = cert_b64
            elif self._backend == "win" and not remote_sid:
                return b"\x08\x04"

        r = self._http.post(f"{self.host}/challenge", json=payload, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"Prism CDM challenge failed: {r.text}")

        data = r.json()
        self._pending_cert[session_id] = (False, None)
        if data.get("from_cache_db") and data.get("keys"):
            self._sessions[session_id] = None
            self._cached_keys[session_id] = [Key(k["kid"], k["key"], "CONTENT") for k in data["keys"] if k.get("key")]
            logger.info(f"Prism CDM: served {len(self._cached_keys[session_id])} keys from cache DB")
            return b""

        self._sessions[session_id] = data["session_id"]
        return base64.b64decode(data["challenge"])

    def parse_license(self, session_id: bytes, license_message) -> None:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism CDM: invalid session ID: {session_id.hex()}")

        remote_sid = self._sessions[session_id]
        if not remote_sid:
            if self._cached_keys.get(session_id):
                return
            raise InvalidSession("Prism CDM: get_license_challenge must be called before parse_license")

        if isinstance(license_message, str):
            if self._is_playready and license_message.lstrip().startswith("<"):
                lic_b64 = base64.b64encode(license_message.encode("utf-8")).decode("utf-8")
            else:
                lic_b64 = license_message
        elif isinstance(license_message, (bytes, bytearray)):
            lic_b64 = base64.b64encode(license_message).decode("utf-8")
        else:
            lic_b64 = base64.b64encode(bytes(license_message)).decode("utf-8")

        parse_payload: dict = {"session_id": remote_sid, "license": lic_b64}
        if self._backend:
            parse_payload["system"] = self._backend
        if self._scheme:
            parse_payload["scheme"] = self._scheme
        r = self._http.post(f"{self.host}/parse", json=parse_payload, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"Prism CDM parse failed: {r.text}")

        # Server auto-closes the native session once /parse completes.
        self._sessions[session_id] = None
        raw_keys = r.json().get("keys", [])
        self._cached_keys[session_id] = [Key(k["kid"], k["key"], "CONTENT") for k in raw_keys if k.get("key")]
        logger.info(f"Prism CDM: parsed license and cached {len(self._cached_keys[session_id])} keys")

    def get_keys(self, session_id: bytes, type_: str | None = None) -> list[Key]:
        keys = self._cached_keys.get(session_id, [])
        return [k for k in keys if k.type == type_] if type_ else keys


class PrismFairPlayCdm:
    def __init__(self, host: str, secret: str = "", timeout: float = 15.0, **_ignored):
        host = str(host or "").strip().rstrip("/")
        if not host:
            raise ValueError("Prism FairPlay CDM: 'host' is required")

        self.host = host
        self.secret = str(secret or "").strip()
        self.timeout = float(timeout or 15.0)

        self._http = requests.Session()
        if self.secret:
            self._http.headers["X-API-Key"] = self.secret

        self._sessions: dict[bytes, str | None] = {}
        self._certificates: dict[bytes, str | None] = {}
        self._cached_keys: dict[bytes, list[FairPlayKey]] = {}

    def open(self) -> bytes:
        session_id = secrets.token_bytes(16)
        self._sessions[session_id] = None
        self._certificates[session_id] = None
        self._cached_keys[session_id] = []
        return session_id

    def close(self, session_id: bytes) -> None:
        remote_sid = self._sessions.pop(session_id, None)
        self._certificates.pop(session_id, None)
        self._cached_keys.pop(session_id, None)
        if remote_sid:
            try:
                self._http.delete(f"{self.host}/session/{remote_sid}", timeout=5)
            except Exception:
                logger.debug(f"Prism FairPlay CDM: failed to release remote session {remote_sid}")

    def set_certificate(self, session_id: bytes, certificate: bytes | bytearray | str | None) -> None:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism FairPlay CDM: invalid session ID: {session_id.hex()}")
        self._certificates[session_id] = _to_b64(certificate) if certificate else None

    set_service_certificate = set_certificate

    def get_spc(
        self,
        session_id: bytes,
        asset_id: bytes | bytearray | str,
        certificate: bytes | bytearray | str | None = None,
        *,
        rotate_uuid: bool = False,
    ) -> bytes:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism FairPlay CDM: invalid session ID: {session_id.hex()}")

        cert_b64 = _to_b64(certificate) if certificate is not None else self._certificates.get(session_id)
        if not cert_b64:
            raise ValueError("Prism FairPlay CDM: certificate is required before get_spc")

        payload: dict = {"certificate": cert_b64}
        if isinstance(asset_id, (bytes, bytearray)):
            payload["asset_id_b64"] = base64.b64encode(bytes(asset_id)).decode("ascii")
        elif isinstance(asset_id, str):
            payload["asset_id"] = asset_id
        else:
            raise TypeError(f"Prism FairPlay CDM: unsupported asset_id type: {type(asset_id)!r}")
        if rotate_uuid:
            payload["rotate_uuid"] = True

        # Release any previously unparsed remote session bound to this local session_id.
        prev_remote_sid = self._sessions.get(session_id)
        if prev_remote_sid:
            try:
                self._http.delete(f"{self.host}/session/{prev_remote_sid}", timeout=5)
            except Exception:
                pass
            self._sessions[session_id] = None

        r = self._http.post(f"{self.host}/spc", json=payload, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"Prism FairPlay CDM /spc failed ({r.status_code}): {r.text}")

        data = r.json()
        spc_b64 = data.get("spc") or data.get("challenge")
        if not spc_b64 or not data.get("session_id"):
            raise RuntimeError(f"Prism FairPlay CDM /spc returned incomplete payload: {list(data.keys())}")

        self._sessions[session_id] = str(data["session_id"])
        self._cached_keys[session_id] = []
        return base64.b64decode(spc_b64)

    def get_license_challenge(
        self,
        session_id: bytes,
        asset_id: bytes | bytearray | str,
        *_args,
        certificate: bytes | bytearray | str | None = None,
        rotate_uuid: bool = False,
        **_kwargs,
    ) -> bytes:
        return self.get_spc(session_id, asset_id, certificate=certificate, rotate_uuid=rotate_uuid)

    def unpack_ckc(self, session_id: bytes, ckc: bytes | bytearray | str, kid: str | None = None) -> tuple[bytes, bytes]:
        if session_id not in self._sessions:
            raise InvalidSession(f"Prism FairPlay CDM: invalid session ID: {session_id.hex()}")

        remote_sid = self._sessions.get(session_id)
        if not remote_sid:
            raise InvalidSession("Prism FairPlay CDM: get_spc must be called before unpack_ckc")

        ckc_b64 = _to_b64(ckc)
        r = self._http.post(
            f"{self.host}/ckc",
            json={"session_id": remote_sid, "ckc": ckc_b64},
            timeout=self.timeout,
        )
        # Server consumes/releases the native session on /ckc regardless of outcome.
        self._sessions[session_id] = None
        if r.status_code != 200:
            raise RuntimeError(f"Prism FairPlay CDM /ckc failed ({r.status_code}): {r.text}")

        data = r.json()
        key_hex = str(data.get("key") or "").strip().lower()
        iv_hex = str(data.get("iv") or "").strip().lower()
        if len(key_hex) != 32 or len(iv_hex) != 32:
            raise RuntimeError(f"Prism FairPlay CDM /ckc returned invalid key/iv: {data}")

        key_bytes = bytes.fromhex(key_hex)
        iv_bytes = bytes.fromhex(iv_hex)
        norm_kid = (kid or "").replace("-", "").strip().lower()
        if len(norm_kid) != 32:
            norm_kid = "0" * 32
        self._cached_keys[session_id] = [FairPlayKey(norm_kid, key_bytes, iv_bytes, "CONTENT")]
        logger.debug(f"Prism FairPlay CDM: unpacked CKC (verified={data.get('verified')})")
        return key_bytes, iv_bytes

    def parse_license(self, session_id: bytes, license_message: bytes | bytearray | str, kid: str | None = None) -> None:
        self.unpack_ckc(session_id, license_message, kid=kid)

    def get_keys(self, session_id: bytes, type_: str | None = None) -> list[FairPlayKey]:
        keys = self._cached_keys.get(session_id, [])
        return [k for k in keys if k.type == type_] if type_ else list(keys)


def build_prism_cdm(cfg: dict | None = None) -> PrismCdm:
    """Build a PrismCdm client (Widevine or PlayReady SL2000) from a remote_cdm config mapping."""
    cfg = dict(cfg or {})
    return PrismCdm(
        host=cfg.get("host", ""),
        secret=cfg.get("secret", ""),
        backend=cfg.get("backend"),
        scheme=cfg.get("scheme"),
        use_cache=cfg.get("use_cache", True),
    )


def build_prism_fairplay_cdm(cfg: dict | None = None) -> PrismFairPlayCdm:
    """Build a PrismFairPlayCdm client from a remote_cdm config mapping."""
    cfg = dict(cfg or {})
    return PrismFairPlayCdm(
        host=cfg.get("host", ""),
        secret=cfg.get("secret", ""),
        timeout=float(cfg.get("timeout", 15.0)),
    )


def remote_system(cfg: dict) -> str:
    if _is_fairplay_cfg(cfg):
        return "fairplay"
    return "playready" if _is_playready_cfg(cfg) else "widevine"


def label(cfg: dict) -> str:
    """Short label shown in logs (``prism``, ``prism SL2K``, or ``prism FR``)."""
    base = str(cfg.get("id") or "prism")
    if _is_fairplay_cfg(cfg):
        return f"{base} FR"
    return f"{base} SL2K" if _is_playready_cfg(cfg) else base


def describe(cfg: dict) -> dict:
    """Name / device type / level shown for this CDM."""
    if _is_fairplay_cfg(cfg):
        return {"name": "prism", "type": "FAIRPLAY", "security_level": None}
    if _is_playready_cfg(cfg):
        return {"name": "prism", "type": None, "security_level": 2000}
    return {"name": "prism", "type": "CHROME", "security_level": None}


def build(cfg: dict, system: str):
    """Build the Prism client from a ``DRM.remote_cdm.prism*`` block (Widevine, PlayReady SL2000, or FairPlay)."""
    if system not in ("widevine", "playready", "fairplay"):
        raise ValueError(f"Prism CDM does not support system '{system}'")
    cfg = dict(cfg)
    cfg.pop("system", None)
    if system == "fairplay":
        return build_prism_fairplay_cdm(cfg)
    if system == "playready":
        cfg.setdefault("backend", "win")
        cfg.setdefault("scheme", "sl2k")
    return build_prism_cdm(cfg)
