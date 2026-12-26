# 05.10.26

import logging
from typing import Any

from rich.markup import escape

from VibraVid.core.drm.system import DRMType
from VibraVid.core.ui.bar_manager import console
from VibraVid.core.utils.resolution import stream_height

logger = logging.getLogger(__name__)
_DRM_TYPE_NAMES = {DRMType.WIDEVINE: "widevine", DRMType.PLAYREADY: "playready", DRMType.FAIRPLAY: "fairplay"}
_DRM_ALIASES = {
    "wv": DRMType.WIDEVINE,
    "widevine": DRMType.WIDEVINE,
    "pr": DRMType.PLAYREADY,
    "playready": DRMType.PLAYREADY,
    "fr": DRMType.FAIRPLAY,
    "fp": DRMType.FAIRPLAY,
    "fairplay": DRMType.FAIRPLAY,
}


def normalize_drm_choice(value: str | None) -> str | None:
    """Normalize a DRM selector ('wv'/'widevine'/'pr'/'playready'/'fr'/'fp'/'fairplay') to a DRMType constant."""
    if not value:
        return None
    s = str(value).strip().lower()
    if s in _DRM_ALIASES:
        return _DRM_ALIASES[s]
    upper = s.upper()
    if upper in _DRM_TYPE_NAMES:
        return upper
    return None


def resolve_service_drm(
    site_name: str | None = None,
    *,
    supported: tuple[str, ...] = (DRMType.PLAYREADY, DRMType.WIDEVINE),
    default: str | None = None,
    explicit: str | None = None,
    option_keys: tuple[str, ...] = ("drm_type", "drm"),
) -> str:
    """Pick the DRMType for a service in one place.

    Precedence:
      1. *explicit* value or CLI option from ``context_tracker.site_options`` (when in *supported*).
      2. Sole explicitly configured CDM system (``--cdm`` / ``login.toml`` / ``config.toml``, ignoring ``search``) in *supported*.
      3. *default* (or the first entry of *supported*).
    """
    if not supported:
        return default or DRMType.PLAYREADY

    fallback = default if default in supported else supported[0]

    raw = explicit
    if not raw or site_name is None:
        from VibraVid.core.ui.tracker import context_tracker

        if not raw:
            opts = getattr(context_tracker, "site_options", None) or {}
            for key in option_keys:
                if opts.get(key):
                    raw = opts[key]
                    break
        if site_name is None:
            site_name = getattr(context_tracker, "site_name", None)

    chosen_explicit = normalize_drm_choice(raw)
    if chosen_explicit and chosen_explicit in supported:
        return chosen_explicit

    try:
        from VibraVid.setup.device_install import resolve_cdm

        chosen = resolve_cdm(site_name)
        explicit_systems = [
            drm_code
            for drm_code, origin in (
                (DRMType.WIDEVINE, getattr(chosen, "widevine_origin", None)),
                (DRMType.PLAYREADY, getattr(chosen, "playready_origin", None)),
                (DRMType.FAIRPLAY, getattr(chosen, "fairplay_origin", None)),
            )
            if drm_code in supported and origin and origin != "search"
        ]
        if len(explicit_systems) == 1:
            return explicit_systems[0]
    except Exception:
        pass

    return fallback


def effective_manual_key(key: Any) -> Any:
    """The manual key to use: the one a service passes explicitly, else the ``--key`` given on a ``-i`` run."""
    if key:
        return key

    from VibraVid.core.ui.tracker import context_tracker
    return (context_tracker.site_options or {}).get("key") or None


def manual_keys(key: Any) -> list[str]:
    """Normalize a manually supplied key (one ``"kid:key"`` string or an iterable of them) to a list."""
    return [key] if isinstance(key, str) else list(key)


def selected_video_height(streams) -> int:
    """Height of the tallest video stream downloaded (the selected one and the extra qualities), 0 when none is: what the per-quality ``cdm`` rules compare against."""
    tallest = 0
    for stream in streams or []:
        if getattr(stream, "type", "") != "video" or not (getattr(stream, "selected", False) or getattr(stream, "extra_quality", "")):
            continue

        tallest = max(tallest, stream_height(stream))

    return tallest


def fetch_drm_keys(
    drm_manager,
    drm_psshs: dict[str, list[dict]],
    *,
    preference: str,
    license_url: str | None,
    license_headers: dict | None,
    key: Any,
    license_data: dict | None = None,
    license_certificate: str | None = None,
    license_request_fn=None,
    cross_drm_fallback: bool = False,
    fairplay: bool = False,
    swallow_errors: bool = False,
    widevine_license_data: bool = True,
    manual_key_fallback: bool = True,
    height: int | None = None,
) -> list[str]:
    """
    ===================================  =====  =====  =====  =================
    flag                                 HLS    DASH   ISM    DASH extra audio
    ===================================  =====  =====  =====  =================
    ``cross_drm_fallback``               no     yes    yes    yes
    ``fairplay``                         yes    no     no     no
    ``swallow_errors``                   yes    no     yes    no
    ``widevine_license_data``            yes    yes    yes    no
    ``manual_key_fallback``              yes    yes    yes    no
    ``license_request_fn`` forwarded     yes    yes    no     yes
    ===================================  =====  =====  =====  =================
    """
    keys = None
    if height is not None:
        drm_manager.select_cdm(height)
    
    effective_pref = _effective_preference(drm_psshs, preference, cross_drm_fallback)
    warn_unused_cli_cdm(drm_manager, effective_pref)

    def _resolve(label: str, call):
        if not swallow_errors:
            return call()
        try:
            return call()
        except Exception as exc:
            logger.error(f"{label} key fetch failed: {exc}")
            return None

    if effective_pref == DRMType.WIDEVINE and drm_psshs.get(DRMType.WIDEVINE):
        keys = _resolve(
            "Widevine",
            lambda: drm_manager.get_wv_keys(
                drm_psshs[DRMType.WIDEVINE],
                license_url,
                license_data=license_data if widevine_license_data else None,
                license_certificate=license_certificate,
                headers=license_headers,
                key=key,
                license_request_fn=license_request_fn,
            ),
        )

    if effective_pref == DRMType.PLAYREADY and drm_psshs.get(DRMType.PLAYREADY):
        keys = _resolve(
            "PlayReady",
            lambda: drm_manager.get_pr_keys(
                drm_psshs[DRMType.PLAYREADY],
                license_url,
                headers=license_headers,
                key=key,
                license_data=license_data,
                license_request_fn=license_request_fn,
            ),
        )

    if fairplay and effective_pref == DRMType.FAIRPLAY and drm_psshs.get(DRMType.FAIRPLAY):
        keys = _resolve(
            "FairPlay",
            lambda: drm_manager.get_fp_keys(
                drm_psshs[DRMType.FAIRPLAY],
                license_url,
                headers=license_headers,
                key=key,
                license_data=license_data,
                license_certificate=license_certificate,
                license_request_fn=license_request_fn,
            ),
        )

    if manual_key_fallback and not keys and key:
        keys = manual_keys(key)

    return keys or []

def warn_unused_cli_cdm(drm_manager, drm_type: str) -> None:
    """Say so when ``--cdm`` only picked a CDM for another DRM system than the one this download uses (e.g. a Widevine-only CDM on a PlayReady service)."""
    from VibraVid.setup import CLI_ORIGIN

    names = {
        DRMType.WIDEVINE: ("widevine", "Widevine"),
        DRMType.PLAYREADY: ("playready", "PlayReady"),
        DRMType.FAIRPLAY: ("fairplay", "FairPlay"),
    }
    if drm_manager is None or drm_type not in names or getattr(drm_manager, "_cli_cdm_warned", False):
        return

    used, used_name = names[drm_type]
    used_origin = str(getattr(drm_manager, f"{used}_cdm_origin", None) or "")
    if used_origin.startswith(CLI_ORIGIN):
        return

    other_match = next(
        (
            (sys_key, sys_name)
            for code, (sys_key, sys_name) in names.items()
            if code != drm_type and str(getattr(drm_manager, f"{sys_key}_cdm_origin", None) or "").startswith(CLI_ORIGIN)
        ),
        None,
    )
    if other_match is None:
        return

    other, other_name = other_match
    drm_manager._cli_cdm_warned = True
    label_fn = getattr(drm_manager, "cdm_label", None)
    forced = label_fn(other) if label_fn else None
    fallback = label_fn(used) if label_fn else None
    console.print(
        f"[yellow]{escape(CLI_ORIGIN)} {escape(forced or '?')} covers {other_name} only; this service uses {used_name} "
        f"-> using {escape(fallback or '?')} (why: {escape(used_origin or '?')})"
    )


def _effective_preference(drm_psshs: dict[str, list[dict]], preference: str, cross_drm_fallback: bool) -> str:
    """*preference*, or the other of Widevine/PlayReady when the manifest only carries that one."""
    if cross_drm_fallback and not drm_psshs.get(preference) and preference in (DRMType.WIDEVINE, DRMType.PLAYREADY):
        other = DRMType.PLAYREADY if preference == DRMType.WIDEVINE else DRMType.WIDEVINE
        if drm_psshs.get(other):
            return other
    return preference


def build_key_fallback(
    drm_manager,
    drm_psshs: dict[str, list[dict]],
    *,
    preference: str,
    license_url: str | None,
    license_headers: dict | None,
    license_data: dict | None = None,
    license_certificate: str | None = None,
    license_request_fn=None,
    cross_drm_fallback: bool = False,
):
    """KeyFallback for the same DRM type/license fetch_drm_keys resolved with, or None when there is nothing to fall back on."""
    from VibraVid.core.drm.key_fallback import KeyFallback

    effective_pref = _effective_preference(drm_psshs, preference, cross_drm_fallback)
    pssh_list = drm_psshs.get(effective_pref) or []
    if drm_manager is None or not pssh_list or effective_pref not in _DRM_TYPE_NAMES:
        return None

    return KeyFallback(
        drm_manager,
        _DRM_TYPE_NAMES[effective_pref],
        pssh_list,
        license_url=license_url,
        license_headers=license_headers,
        license_data=license_data,
        license_certificate=license_certificate,
        license_request_fn=license_request_fn,
    )
