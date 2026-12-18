# 17.12.26

from __future__ import annotations

import logging
from pathlib import Path

from VibraVid.utils import config_manager

from .tagging import _fetch_cover, detect_image_mime

logger = logging.getLogger(__name__)


def _flag(key: str, default: bool = True) -> bool:
    try:
        val = config_manager.config.get_bool("DOWNLOAD", key, default=default)
        return bool(val)
    except Exception:
        return default


def write_lyrics_lrc(audio_path: str, lyrics: str | None) -> str | None:
    """Write an external `<track>.lrc` sidecar next to *audio_path* when enabled in config."""
    if not lyrics or not audio_path or not _flag("save_lyrics_lrc", default=True):
        return None
    text = str(lyrics).strip()
    if not text:
        return None

    p = Path(audio_path)
    lrc_path = p.with_suffix(".lrc")
    try:
        lrc_path.write_text(text + "\n", encoding="utf-8")
        logger.info(f"Lyrics sidecar written: {lrc_path.name}")
        return str(lrc_path)
    except Exception as exc:
        logger.warning(f"Failed to write .lrc sidecar for {p.name}: {exc}")
        return None


def write_folder_cover(audio_path: str, cover_url: str | None) -> str | None:
    """Save `cover.jpg` (or `.png`/`.webp`) once in the album/show folder when enabled in config."""
    if not cover_url or not audio_path or not _flag("save_album_cover", default=True):
        return None

    folder = Path(audio_path).parent
    if not folder.is_dir():
        return None

    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        existing = folder / f"cover{ext}"
        if existing.is_file() and existing.stat().st_size > 0:
            return str(existing)

    data = _fetch_cover(cover_url)
    if not data:
        return None

    _, ext = detect_image_mime(data)
    cover_path = folder / f"cover{ext}"
    try:
        cover_path.write_bytes(data)
        logger.info(f"Folder cover saved: {cover_path}")
        return str(cover_path)
    except Exception as exc:
        logger.warning(f"Failed to write folder cover in {folder}: {exc}")
        return None
