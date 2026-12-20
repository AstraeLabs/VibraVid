# 20.12.26

import base64
import json
import logging
from collections.abc import Callable

from rich.console import Console

from VibraVid.core.decryptor import KeysManager
from VibraVid.core.drm.cdm.remote.remote_cdm_api import build_remote_cdm, remote_label
from VibraVid.core.drm.system import _DRMSystems, accumulate_content_key, cdm_load_line, normalize_kid
from VibraVid.utils.http_client import create_client

console = Console()
logger = logging.getLogger(__name__)


def _unwrap_ckc_payload(response) -> bytes | None:
    """Extract raw CKC bytes from an HTTP KSM response (raw binary, base64 text, or JSON wrapper)."""
    content_type = (response.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        data = response.json()
        if isinstance(data, dict):
            for field in ("ckc", "license", "CKC", "data"):
                val = data.get(field)
                if isinstance(val, str) and val.strip():
                    return base64.b64decode(val.strip())
        return None
    raw = response.content
    if not raw:
        return None
    text = raw.strip()
    if text.startswith(b"<ckc>") and text.endswith(b"</ckc>"):
        return base64.b64decode(text[5:-6].strip())
    return raw


def get_fairplay_keys(
    pssh_list: list[dict],
    license_url: str,
    cdm_remote_api: dict = None,
    cdm_local: dict = None,
    headers: dict = None,
    key: str = None,
    license_data: dict = None,
    license_certificate: bytes | str = None,
    license_request_fn: Callable[[bytes, dict], bytes] | None = None,
    cdm_origin: str | None = None,
    fresh_license: bool = False,
):
    """Extract FairPlay CONTENT keys (IV:KEY or KID:KEY) using a configured FairPlay remote or local CDM."""
    del fresh_license
    if key:
        manual = KeysManager(key)
        return manual if manual else None

    cdm_remote_api = cdm_remote_api if cdm_remote_api else None
    if cdm_remote_api is None and not cdm_local:
        logger.error("FairPlay: no CDM configured (no remote CDM and no local_cdm)")
        console.print(
            "[red]Error: no FairPlay CDM configured. Database lookup will continue."
            "\n[yellow]Define [white][DRM.remote_cdm.prism_safari][/white] (or [white][DRM.local_cdm.<id>][/white]) in config.toml and set [white]cdm = \"prism_safari\"[/white]."
        )
        return None

    if license_url is None and license_request_fn is None:
        logger.error("FairPlay: no license_url and no license_request_fn — skipping CDM")
        console.print("[red]No license URL and no custom license request function — skipping FairPlay CDM extraction.")
        return None

    if not license_certificate:
        logger.error("FairPlay: no FairPlay application certificate provided — skipping CDM")
        console.print("[red]No FairPlay application certificate provided — skipping FairPlay CDM extraction.")
        return None

    if cdm_remote_api is not None:
        console.print(f"\n{cdm_load_line('remote ' + remote_label(cdm_remote_api), cdm_origin)}")
        try:
            cdm = build_remote_cdm(cdm_remote_api, "fairplay")
        except Exception as e:
            logger.error(f"Error initializing remote FairPlay CDM: {e}")
            console.print(f"[red]Error initializing remote FairPlay CDM: {e}")
            return None
    else:
        console.print(f"\n{cdm_load_line('local:' + str(cdm_local.get('id', '?')), cdm_origin)}")
        try:
            from VibraVid.core.drm.cdm.local.local_cdm import build_local_device

            cdm = build_local_device(cdm_local)
        except Exception as e:
            logger.error(f"Error loading local FairPlay CDM device: {e}")
            console.print(f"[red]Error loading local FairPlay CDM device: {e}")
            return None

    session_id = cdm.open()
    all_content_keys: list[str] = []
    extracted_kids: set[str] = set()

    try:
        cdm.set_certificate(session_id, license_certificate)
        for item in pssh_list:
            raw_pssh = item.get("pssh") or ""
            uri_val = (
                item.get("uri")
                or item.get("key_uri")
                or _DRMSystems.extract_skd_from_fairplay_pssh(raw_pssh)
                or raw_pssh
            )
            asset_id = item.get("asset_id") or uri_val
            asset_id_fn = getattr(license_request_fn, "asset_id_fn", None)
            if callable(asset_id_fn) and asset_id:
                asset_id = asset_id_fn(asset_id, item)
            kid_info = normalize_kid(item.get("kid", "N/A"))
            type_info = item.get("type", "FairPlay")

            if not asset_id:
                continue
            if kid_info and kid_info != "n/a" and not KeysManager.is_zero_kid(kid_info) and kid_info in extracted_kids:
                continue

            if raw_pssh and not str(raw_pssh).lower().startswith("skd:"):
                pssh_disp = str(raw_pssh)
            else:
                pssh_disp = _DRMSystems.build_fairplay_pssh(
                    str(uri_val), kid_info if kid_info and kid_info != "n/a" else None
                )
            uri_suffix = f" [cyan]URI: [yellow]{uri_val}" if str(uri_val) != pssh_disp else ""
            console.print(f"[red]{type_info} [cyan](PSSH: [yellow]{pssh_disp[:30]}...[cyan] KID: [red]{kid_info}{uri_suffix}[cyan])")
            spc = cdm.get_spc(session_id, asset_id)

            if license_request_fn is not None:
                try:
                    ckc_bytes = license_request_fn(spc, item)
                except Exception as e:
                    logger.error(f"FairPlay custom license request error for {kid_info}: {e}")
                    console.print(f"[red]FairPlay license request error: {e}")
                    continue
            else:
                req_headers = (headers or {}).copy()
                if license_data:
                    body = json.dumps({**license_data, "spc": base64.b64encode(spc).decode("ascii")}).encode("utf-8")
                    req_headers.setdefault("Content-Type", "application/json")
                else:
                    body = spc
                    req_headers.setdefault("Content-Type", "application/octet-stream")
                try:
                    with create_client(headers=req_headers) as client:
                        resp = client.post(license_url, data=body)
                except Exception as e:
                    logger.error(f"FairPlay license request error for {kid_info}: {e}")
                    console.print(f"[red]FairPlay license request error: {e}")
                    continue

                if resp.status_code != 200:
                    logger.error(f"FairPlay license HTTP {resp.status_code} for {kid_info}")
                    console.print(f"[red]FairPlay license error: HTTP {resp.status_code}")
                    continue
                ckc_bytes = _unwrap_ckc_payload(resp)

            if not ckc_bytes:
                console.print("[red]FairPlay CKC response is empty")
                continue

            try:
                key_bytes, iv_bytes = cdm.unpack_ckc(session_id, ckc_bytes, kid=kid_info if kid_info != "n/a" else None)
                if kid_info and kid_info != "n/a" and len(kid_info) == 32 and not KeysManager.is_zero_kid(kid_info):
                    effective_kid = kid_info
                elif iv_bytes and len(iv_bytes) == 16:
                    effective_kid = iv_bytes.hex()
                else:
                    effective_kid = "0" * 32
                accumulate_content_key(all_content_keys, extracted_kids, effective_kid, key_bytes.hex())
            except Exception as e:
                logger.error(f"FairPlay CKC unpack error for {kid_info}: {e}")
                console.print(f"[red]FairPlay CKC unpack error: {e}")
                continue

        if not all_content_keys:
            console.print("[yellow]No FairPlay keys extracted")

        return KeysManager(all_content_keys) if all_content_keys else None
    finally:
        cdm.close(session_id)
