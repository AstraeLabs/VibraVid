"""Video resolution labels shared by provider discovery and GUI selection."""
import re

from .resolution import classify_resolution, parse_height

# Default ceiling on the quality a user may pick in the GUI/Watchlist, kept at
# 1080p so behaviour is unchanged unless the ceiling is raised in config.
DEFAULT_MAX_QUALITY = 1080
# Highest tier classify_resolution can label; a config value above this would
# only ever reject every real stream, so clamp to it.
_TOP_TIER_HEIGHT = 4320
STANDARD_QUALITIES = ("4320p", "2880p", "2160p", "1440p", "1080p", "720p", "480p")
_QUALITY_LIST_SPLIT_RE = re.compile(r"[\s,;|+]+")


def parse_quality_list(value) -> list[str]:
    """``"1080p, 720"`` -> ``["1080p", "720p"]`` (also ``4k``, ``2k``, ``uhd``...), duplicates dropped: the extra qualities of ``--extra-video``. ValueError on anything that is not a quality."""
    qualities: list[str] = []
    for token in _QUALITY_LIST_SPLIT_RE.split(str(value or "").strip()):
        if not token:
            continue
        height = parse_height(token)
        if not height:
            raise ValueError(f"{token!r} is not a video quality (e.g. 1080p, 720p, 4k)")
        if f"{height}p" not in qualities:
            qualities.append(f"{height}p")
    return qualities


def max_selectable_quality() -> int:
    """Highest video height a user may pick in the GUI/Watchlist.

    Read from ``[DOWNLOAD] max_quality`` (a pixel height, e.g. ``1080``,
    ``1440``, ``2160``; a trailing ``p`` is tolerated). Defaults to
    :data:`DEFAULT_MAX_QUALITY` for backwards compatibility and is clamped to
    the tiers the classifier knows. This limits only manual selection: the
    automatic ``select_video = "best"`` path always takes the highest the
    source offers and is not bound by this value.
    """
    from VibraVid.utils import config_manager
    raw = config_manager.config.get("DOWNLOAD", "max_quality", default=DEFAULT_MAX_QUALITY)
    return min(parse_height(raw) or DEFAULT_MAX_QUALITY, _TOP_TIER_HEIGHT)


def selectable_qualities() -> list[str]:
    """The standard steps up to ``max_selectable_quality()``, highest first: one list for the server and the pickers."""
    ceiling = max_selectable_quality()
    return [quality for quality in STANDARD_QUALITIES if int(quality[:-1]) <= ceiling]


def normalize_quality(value: str | None) -> str:
    value = str(value or "").strip().lower()
    if value in {"", "config"}:
        return ""
    height = parse_height(value)
    if not height or height > max_selectable_quality():
        raise ValueError("Invalid video quality")
    return f"{height}p"


def stream_quality(stream) -> str:
    width, height = getattr(stream, "width", 0), getattr(stream, "height", 0)
    if width or height:
        return classify_resolution(width, height)
    resolution = str(getattr(stream, "resolution", "") or "")
    match = re.fullmatch(r"(\d+)[xX](\d+)", resolution)
    if match:
        return classify_resolution(int(match[1]), int(match[2]))
    return resolution if re.fullmatch(r"\d+p", resolution) else ""


def manifest_qualities(url: str, headers: dict | None = None) -> list[str]:
    """Read an HLS master from the provider; never download video segments."""
    from VibraVid.core.manifest.m3u8 import HLSParser
    parser = HLSParser(url, headers)
    if not parser.fetch_manifest():
        raise ValueError("Unable to read the provider's video manifest")
    qualities = {stream_quality(s) for s in parser.parse_streams() if s.type == "video"}
    return sorted(qualities - {""}, key=lambda q: int(q[:-1]), reverse=True)
