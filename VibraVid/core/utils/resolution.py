# 19.08.26

import re

_WIDTH_TOLERANCE = 0.98
_HEIGHT_RE = re.compile(r"(\d+)p?", re.IGNORECASE)
_HEIGHT_NAMES = {"8k": 4320, "4k": 2160, "uhd": 2160, "2k": 1440, "qhd": 1440, "fhd": 1080}
RESOLUTION_TIERS = [
    (4320, 7680, "4320p"),
    (2880, 5120, "2880p"),
    (2160, 3840, "2160p"),
    (1440, 2560, "1440p"),
    (1080, 1920, "1080p"),
    (900, 1600, "900p"),
    (768, 1366, "768p"),
    (720, 1280, "720p"),
    (540, 960, "540p"),
    (480, 854, "480p"),
    (360, 640, "360p"),
    (240, 426, "240p"),
    (144, 256, "144p"),
]


def parse_height(value) -> int | None:
    """The height a quality names: ``1080``, ``"1080p"``, ``"4k"`` -> 1080, 1080, 2160; None when it names none. The one parser behind ``-sv``, ``--extra-video``, ``max_quality`` and the GUI quality pickers."""
    text = str(value if value is not None else "").strip().lower()
    match = _HEIGHT_RE.fullmatch(text)
    return int(match[1]) if match else _HEIGHT_NAMES.get(text)


def stream_height(stream) -> int:
    """Height of a video stream, read from its resolution (``1920x1080``, ``1080p``) when the manifest gives no height; 0 when unknown."""
    height = getattr(stream, "height", 0) or 0
    if height:
        return int(height)
    return parse_height(str(getattr(stream, "resolution", "") or "").lower().split("x")[-1]) or 0


def classify_resolution(width, height) -> str:
    for min_h, min_w, label in RESOLUTION_TIERS:
        if (height and height >= min_h) or (width and width >= min_w * _WIDTH_TOLERANCE):
            return label
    if height:
        return f"{height}p"
    return ""
