# 11.12.26

from VibraVid.core.downloader.util._drm_probe import DRMProbe
from VibraVid.core.manifest.stream import track_label
from VibraVid.core.velora.util._dash import _iter_top_boxes

from .items import RestreamError

CLEAR_METHODS = frozenset({"", "NONE"})
PLAYER_METHOD = "AES-128"
PROTECTION_BOX = b"sinf"  # every encrypted track of an MP4 describes its protection in one


class ProtectedError(RestreamError):
    def __init__(self, what: str, system: str = "DRM"):
        super().__init__(f"{what} is protected by {system}: titles with DRM cannot be streamed to Jellyfin", 403)


def check_key(key) -> None:
    """The service gave a decryption key: the media is encrypted, whatever its manifest says."""
    if key:
        raise ProtectedError("This title")


def check_stream(stream) -> None:
    """A selected track, from what the manifest says about it."""
    drm = getattr(stream, "drm", None)
    if drm is not None and drm.is_encrypted():
        system = drm.get_drm_display()
        raise ProtectedError(f"The {track_label(stream)} track", system if system not in ("-", "UNK") else "DRM")


def check_segments(stream, segments: list[dict]) -> None:
    """The segments of a track, from the encryption its playlist declares."""
    for segment in segments:
        enc = segment.get("enc") or {}
        method = str(enc.get("method") or "").upper()
        if method in CLEAR_METHODS:
            continue
        if method != PLAYER_METHOD or not str(enc.get("key_url") or "").lower().startswith(("http://", "https://")):
            raise ProtectedError(f"The {track_label(stream)} track", method or "DRM")


def check_bytes(data: bytes, what: str = "This title") -> None:
    """The first bytes of a file or the init of a track: the last word when the manifest says nothing."""
    described = any(PROTECTION_BOX in data[start:start + size] for start, kind, size, _header in _iter_top_boxes(data) if kind == b"moov")
    encrypted, scheme, is_widevine, _kid, _pssh = DRMProbe().inspect(data)
    if encrypted or described:  # the probe needs an external tool and answers "clear" without it
        raise ProtectedError(what, "Widevine" if is_widevine else (scheme or "DRM"))
