# 11.12.26

from VibraVid.core.downloader.util._drm_probe import DRMProbe
from VibraVid.core.drm.system import DRMType
from VibraVid.core.manifest.stream import track_label
from VibraVid.core.velora.util._dash import _iter_top_boxes

from .items import RestreamError

CLEAR_METHODS = frozenset({"", "NONE"})
PLAYER_METHOD = "AES-128"
SAMPLE_METHODS = ("SAMPLE-AES", "CBCS", "CENC", "CBC1", "CENS")
FAIRPLAY_KEYS = "skd://"
DECRYPTABLE_SYSTEMS = frozenset({DRMType.WIDEVINE, DRMType.PLAYREADY, DRMType.CLEARKEY})
PROTECTION_BOX = b"sinf"
DOWNLOAD_IT = "download it instead"
SINGLE_FILE = "it is a single file, which VibraVid decrypts only when downloading"
TS_SEGMENTS = "its segments are MPEG-TS, which VibraVid decrypts only when downloading"
NO_CDM = "no CDM can open it"


class ProtectedError(RestreamError):
    """A protection VibraVid cannot remove while the title plays."""

    def __init__(self, what: str, system: str = "DRM", why: str = "VibraVid cannot decrypt it while streaming"):
        super().__init__(f"{what} is protected by {system}: {why}, {DOWNLOAD_IT}", 403)


def _systems(drm) -> set[str]:
    return {name for name in (*getattr(drm, "_drm_types", []), getattr(drm, "drm_type", None)) if name}


def _has_fairplay_cdm() -> bool:
    """True when a FairPlay CDM (remote or local) is configured for the active service."""
    try:
        from VibraVid.core.ui.tracker import context_tracker
        from VibraVid.setup.device_install import resolve_cdm

        site = getattr(context_tracker, "site_name", None) or None
        if not site:
            return False
        chosen = resolve_cdm(site, None)
        return bool(chosen.fairplay_remote or chosen.fairplay_local)
    except Exception:
        return False


def check_stream(stream) -> bool:
    """A selected track, from what the manifest says about it: True when it is protected and VibraVid will decrypt it."""
    drm = getattr(stream, "drm", None)
    if drm is None or not drm.is_encrypted():
        return False
    systems = _systems(drm)
    if DRMType.FAIRPLAY in systems and not systems & DECRYPTABLE_SYSTEMS and not _has_fairplay_cdm():
        raise ProtectedError(f"The {track_label(stream)} track", "FairPlay", NO_CDM)
    return True


def check_segments(stream, segments: list[dict]) -> bool:
    """The segments of an HLS track, from the encryption its playlist declares: True when VibraVid has to decrypt them."""
    has_init = any(segment.get("seg_type") == "init" for segment in segments)
    systems = _systems(getattr(stream, "drm", None))
    what = f"The {track_label(stream)} track"
    encrypted = False
    for segment in segments:
        enc = segment.get("enc") or {}
        method = str(enc.get("method") or "").upper()
        key_url = str(enc.get("key_url") or "").lower()
        if method in CLEAR_METHODS:
            continue
        if method == PLAYER_METHOD and key_url.startswith(("http://", "https://")):
            continue
        if not method.startswith(SAMPLE_METHODS):
            raise ProtectedError(what, method or "DRM")
        if key_url.startswith(FAIRPLAY_KEYS) and not systems & DECRYPTABLE_SYSTEMS and not _has_fairplay_cdm():
            raise ProtectedError(what, "FairPlay", NO_CDM)
        if not has_init:
            raise ProtectedError(what, method, TS_SEGMENTS)
        encrypted = True
    return encrypted


def encrypted_bytes(data: bytes) -> str | None:
    """The protection of the first bytes of a file or of the init of a track (None when clear): the last word when the manifest says nothing."""
    described = any(PROTECTION_BOX in data[start:start + size] for start, kind, size, _header in _iter_top_boxes(data) if kind == b"moov")
    encrypted, scheme, is_widevine, _kid, _pssh = DRMProbe().inspect(data)
    if not (encrypted or described):  # the probe needs an external tool and answers "clear" without it
        return None
    return "Widevine" if is_widevine else (scheme or "DRM")


def check_file(data: bytes) -> None:
    """A title served as one MP4 is played as it is, so its first bytes have to be clear."""
    system = encrypted_bytes(data)
    if system:
        raise ProtectedError("This title", system, SINGLE_FILE)
