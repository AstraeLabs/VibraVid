# 14.10.26

import base64
import logging
import os
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from VibraVid.core.decryptor import KeysManager
from VibraVid.core.decryptor._models import _run_flux_dump
from VibraVid.core.ui.bar_manager import console
from VibraVid.utils.vault._url_utils import clean_license_url

from . import manager as _manager
from .system import DRMType, _DRMSystems, normalize_kid

logger = logging.getLogger(__name__)
TryKeys = Callable[[list[str]], tuple[bool, str | None]]


def _extract_init_pssh_items(init_path: str | None, drm_type: str, kid: str) -> list[dict]:
    """Build CDM pssh_list entries for *drm_type* from flux's cached `-d -j` report on *init_path*."""
    target_code = DRMType.from_scheme(drm_type)
    if target_code == DRMType.UNKNOWN:
        return []

    label = DRMType.display(target_code)
    items: list[dict] = []
    seen: set[str] = set()

    report = _run_flux_dump(init_path) if (init_path and os.path.exists(init_path)) else None
    for entry in (report or {}).get("pssh") or []:
        sys_name = str(entry.get("system") or "").lower()
        entry_code = DRMType.from_scheme(sys_name or entry.get("system_id"))
        pssh_b64 = str(entry.get("pssh_base64") or "").strip()
        if entry_code != target_code or not pssh_b64 or pssh_b64 in seen:
            continue
        seen.add(pssh_b64)

        item: dict[str, Any] = {"pssh": pssh_b64, "kid": kid, "type": label}
        if target_code == DRMType.FAIRPLAY:
            try:
                payload = base64.b64decode(pssh_b64)
            except Exception:
                payload = b""
            if payload.startswith(b"skd://"):
                uri = payload.decode("utf-8", errors="ignore").strip()
            elif sys_name == "fairplay-netflix-variant":
                uri = f"skd://netflix/{pssh_b64}"
            else:
                uri = ""
            if uri:
                item["uri"] = uri
                item["pssh"] = _DRMSystems.build_fairplay_pssh(uri, kid)
            elif payload:
                item["asset_id"] = payload
        items.append(item)

    if not items and target_code == DRMType.WIDEVINE and kid:
        try:
            items.append({"pssh": _DRMSystems.build_widevine_pssh_from_kid(kid), "kid": kid, "type": label})
        except Exception:
            pass

    return items


class KeyFallback:
    """Recover from a key that flux's key-sanity check proved wrong: try every vault's key for the KID, then the CDM."""
    def __init__(
        self,
        drm_manager,
        drm_type: str,
        pssh_list: list[dict] | None = None,
        *,
        license_url: str | None = None,
        license_headers: dict | None = None,
        license_data: dict | None = None,
        license_certificate: str | None = None,
        license_request_fn=None,
    ) -> None:
        self.drm_manager = drm_manager
        self.drm_type = drm_type
        self.pssh_list = list(pssh_list or [])
        self.license_url = license_url
        self.license_request_fn = license_request_fn
        self.base_license_url = clean_license_url(license_url) if license_url else "generic"
        self.pssh = next((i.get("pssh") for i in self.pssh_list if i.get("pssh")), None)
        self.cdm_fn, self.cdm_kwargs = drm_manager.cdm_spec(
            drm_type,
            headers=license_headers,
            license_data=license_data,
            license_certificate=license_certificate,
            license_request_fn=license_request_fn,
        )

        self._resolved: dict[str, str] = {}         # kid -> key proven good
        self._tried: dict[str, set[str]] = {}       # kid -> "kid:key" pairs already tested
        self._exhausted: set[str] = set()
        self._discovered: dict[str, str] = {}       # segment kid (absent from the manifest) -> key found for it
        self._discovery_failed: set[str] = set()
        self._report_threads: dict[str, threading.Thread | None] = {}  # kid -> its wrong-key report in flight
        self._kid_locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @classmethod
    def for_flat(cls, kid: str, pssh: str | None, drm_type: str = "mp4", drm_manager=None) -> "KeyFallback":
        """Vault-only fallback for flat/no-license-URL streams (direct MP4): same "generic" lookup as resolve_flat_key."""
        return cls(drm_manager or _manager.DRMManager(), drm_type, [{"kid": kid, "pssh": pssh}])

    @staticmethod
    def _norm_pair(pair: str) -> str:
        kid, _, key = pair.partition(":")
        return f"{normalize_kid(kid)}:{normalize_kid(key)}"

    def _kid_lock(self, kid: str) -> threading.Lock:
        with self._guard:
            return self._kid_locks.setdefault(kid, threading.Lock())

    def is_cdm_usable(self, has_pssh_override: bool = False) -> bool:
        """CDM fallback needs the CDM enabled, a real DRM type and a way to request a license."""
        return bool(
            _manager.USE_CDM
            and self.drm_type in ("widevine", "playready", "fairplay")
            and (has_pssh_override or self.pssh_list)
            and (self.license_url or self.license_request_fn)
        )

    def apply(self, keys: Any) -> Any:
        """*keys* with every KID already recovered swapped to its good key (unchanged when nothing applies)."""
        with self._guard:
            resolved = dict(self._resolved)
        if not resolved:
            return keys

        pairs = KeysManager.normalize(keys)
        if not any(k in resolved for k, _ in pairs):
            return keys
        return [f"{k}:{resolved.get(k, v)}" for k, v in pairs]

    def add_missing_kid(self, kid: str, keys: Any, *, init_path: str | None = None) -> Any:
        """*keys* plus a key for *kid* when none of them is for it."""
        kid = normalize_kid(kid)
        pairs = KeysManager.normalize(keys)
        if not kid or any(k == kid for k, _ in pairs):
            return keys

        with self._kid_lock(kid):
            key = self._discovered.get(kid)
            if key is None and kid not in self._discovery_failed:
                key, source = self._find_key_for_kid(kid, init_path=init_path)
                if key is None:
                    self._discovery_failed.add(kid)
                else:
                    self._discovered[kid] = key
                    logger.info(f"Key for segment KID {kid} (not declared by the manifest) found via {source}")
                    if source != "license":  # already shown with the other keys of that license
                        console.print(f"[green]\\[+][/green] Key for segment KID [red]{kid}[/red] [cyan]| [#a855f7]{self.drm_manager.vault_label(source)}")

        if key is None:
            return keys
        return [f"{k}:{v}" for k, v in pairs] + [f"{kid}:{key}"]

    def _find_key_for_kid(self, kid: str, init_path: str | None = None) -> tuple[str | None, str]:
        logger.warning(f"Segments are encrypted with KID {kid}, which no resolved key covers (manifest KID mismatch) -- asking the vaults, then the CDM")
        init_psshs = _extract_init_pssh_items(init_path, self.drm_type, kid)
        effective_pssh_list = init_psshs or self.pssh_list
        effective_pssh = next((i.get("pssh") for i in effective_pssh_list if i.get("pssh")), self.pssh)

        key = self.drm_manager._license_extra_keys.get(kid)
        if key:
            logger.info(f"Key for segment KID {kid} already returned by the license request made for the manifest KIDs -- no new request")
            self.drm_manager._store_keys([f"{kid}:{key}"], self.drm_type, self.base_license_url, effective_pssh)
            return key, "license"

        if not self.drm_manager._bypass_cache():
            for pair, source in self.drm_manager._db_lookup_all([kid], self.base_license_url, effective_pssh):
                pair = self._norm_pair(pair)
                found_kid, _, key = pair.partition(":")
                if found_kid == kid and key:
                    return key, source

        if not self.is_cdm_usable(has_pssh_override=bool(init_psshs)):
            logger.info(f"Key for segment KID {kid}: CDM not usable here (disabled, no license or no PSSH) -- vaults only")
            return None, ""

        try:
            cdm_keys = self.drm_manager._cdm_extract(effective_pssh_list, self.license_url, [kid], self.cdm_fn, self.cdm_kwargs, self.drm_type)
        except Exception as e:
            logger.warning(f"Key for segment KID {kid}: CDM extraction failed: {e}")
            return None, ""

        for pair in cdm_keys:
            pair = self._norm_pair(pair)
            found_kid, _, key = pair.partition(":")
            if found_kid == kid and key:
                self.drm_manager._store_keys([pair], self.drm_type, self.base_license_url, effective_pssh)
                return key, "cdm"

        logger.error(f"Key for segment KID {kid}: not returned by the license either")
        return None, ""

    def _candidates(self, kid: str, tried: set[str], found: list[tuple[str, str]]) -> Iterator[tuple[str, str]]:
        """Yield ("kid:key", source): the keys *found* in the vaults first, the CDM only once they are used up."""
        for pair, source in found:
            pair = self._norm_pair(pair)
            if pair not in tried:
                yield pair, source

        if not self.is_cdm_usable():
            logger.info(f"Key fallback for KID {kid}: CDM not usable here (disabled, no license or no PSSH) -- vaults only")
            return

        try:
            cdm_keys = self.drm_manager._cdm_extract(self.pssh_list, self.license_url, [kid], self.cdm_fn, self.cdm_kwargs, self.drm_type)
        except Exception as e:
            logger.warning(f"Key fallback for KID {kid}: CDM extraction failed: {e}")
            return

        for pair in cdm_keys:
            pair = self._norm_pair(pair)
            if pair not in tried:
                yield pair, "cdm"

    def _try(self, kid: str, key: str, current: dict[str, str], try_keys: TryKeys) -> tuple[bool, str | None]:
        trial = [f"{k}:{v}" for k, v in {**current, kid: key}.items()]
        try:
            return try_keys(trial)
        except Exception as e:
            return False, str(e)

    def recover(self, kids: Iterable[str], keys: Any, try_keys: TryKeys) -> bool:
        """Try every vault's key for each KID, then the CDM, until one works (return True) or all fail (return False)."""
        current = dict(KeysManager.normalize(keys))
        kid_list = sorted({normalize_kid(k) for k in kids if k})
        if not kid_list:
            if len(current) != 1:
                logger.warning("Key fallback skipped: the failing track's KID is unknown and several keys are in play")
                return False
            kid_list = list(current)

        for kid in kid_list:
            with self._kid_lock(kid):
                if kid in self._exhausted:
                    continue

                good = self._resolved.get(kid)
                if good is not None:
                    if good != current.get(kid) and self._try(kid, good, current, try_keys)[0]:
                        return True
                    continue

                tried = self._tried.setdefault(kid, set())
                bad = current.get(kid)
                if bad:
                    bad_pair = f"{kid}:{bad}"
                    if bad_pair not in tried:
                        tried.add(bad_pair)
                        self._report_threads[kid] = self.drm_manager.report_wrong_keys([bad_pair], self.license_url, self.pssh)

                found = self.drm_manager._db_lookup_all([kid], self.base_license_url, self.pssh)
                holders = [source for pair, source in found if bad and self._norm_pair(pair) == f"{kid}:{bad}"]
                holder_label = ", ".join(self.drm_manager.vault_label(s) for s in dict.fromkeys(holders))
                logger.warning(f"Key fallback: key for KID {kid} proven wrong -- trying the other vaults' keys, then the CDM")
                console.print(f"[red]\\[-][/red] Wrong key for KID [red]{kid}[/red]" + (f" [cyan]| [#a855f7]{holder_label}" if holder_label else ""))

                for pair, source in self._candidates(kid, tried, found):
                    tried.add(pair)
                    key = pair.split(":", 1)[1]
                    ok, message = self._try(kid, key, current, try_keys)
                    if ok:
                        with self._guard:
                            self._resolved[kid] = key
                        logger.info(f"Key fallback: KID {kid} recovered with the key from {source}")
                        console.print(f"[green]\\[+][/green] Right key for KID [red]{kid}[/red] [cyan]| [#a855f7]{self.drm_manager.vault_label(source)}")
                        origin = None if source == "cdm" else source
                        if bad:
                            self.drm_manager.replace_wrong_key(kid, bad, key, origin, self.base_license_url, self.pssh, wait_for=self._report_threads.get(kid))
                        else:
                            self.drm_manager._store_keys([pair], self.drm_type, self.base_license_url, self.pssh, source=origin)
                        return True

                    logger.warning(f"Key fallback: key for KID {kid} from {source} rejected: {message}")
                    if message and "key is wrong" in message:
                        self.drm_manager.report_wrong_keys([pair], self.license_url, self.pssh)

                self._exhausted.add(kid)
                logger.error(f"Key fallback: no working key for KID {kid} in any vault or the CDM")
                console.print(f"[red]\\[-][/red] No working fallback key for KID [red]{kid}[/red]")

        return False
