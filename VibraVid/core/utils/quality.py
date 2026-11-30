"""Video resolution labels shared by provider discovery and GUI selection."""
import re

from .resolution import classify_resolution

# Default ceiling on the quality a user may pick in the GUI/Watchlist, kept at
# 1080p so behaviour is unchanged unless the ceiling is raised in config.
DEFAULT_MAX_QUALITY = 1080
# Highest tier classify_resolution can label; a config value above this would
# only ever reject every real stream, so clamp to it.
_TOP_TIER_HEIGHT = 4320
# The steps the GUI/Watchlist pickers always offer (a provider may list others, e.g. 900p), highest first
STANDARD_QUALITIES = ("4320p", "2880p", "2160p", "1440p", "1080p", "720p", "480p")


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
    try:
        height = int(str(raw).strip().lower().rstrip("p"))
    except (TypeError, ValueError):
        height = DEFAULT_MAX_QUALITY
    return max(1, min(height, _TOP_TIER_HEIGHT))


def selectable_qualities() -> list[str]:
    """The standard steps up to ``max_selectable_quality()``, highest first: one list for the server and the pickers."""
    ceiling = max_selectable_quality()
    return [quality for quality in STANDARD_QUALITIES if int(quality[:-1]) <= ceiling]


def normalize_quality(value: str | None) -> str:
    value = str(value or "").strip().lower()
    if value in {"", "config"}:
        return ""
    if not re.fullmatch(r"[1-9][0-9]{1,3}p", value) or int(value[:-1]) > max_selectable_quality():
        raise ValueError("Invalid video quality")
    return value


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
