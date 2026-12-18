# 17.12.26

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_TITLE_KEYS = ("track name", "title", "song", "track", "name")
_ARTIST_KEYS = ("artist name(s)", "artist name", "artists", "artist")
_ALBUM_KEYS = ("album name", "album")
_DURATION_MS_KEYS = ("duration (ms)", "duration_ms", "durationms", "ms_played")
_DURATION_S_KEYS = ("duration (s)", "duration_s", "duration", "length")
_ISRC_KEYS = ("isrc", "track isrc")
_DATE_KEYS = ("album release date", "release date", "release_date", "year")


@dataclass
class ImportedTrack:
    """Normalized track record parsed from a Spotify/Exportify CSV, Spotify JSON export, or plain TXT list."""

    title: str
    artists: str = ""
    album: str = ""
    duration_ms: int = 0
    isrc: str = ""
    release_date: str = ""
    source_playlist: str = ""


def _pick_ci(row_ci: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = row_ci.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return ""


def _parse_duration_ms(raw_ms: str, raw_s: str = "") -> int:
    if raw_ms:
        try:
            val = float(raw_ms)
            if val > 0:
                return int(val)
        except (TypeError, ValueError):
            pass

    if raw_s:
        text = raw_s.strip()
        if ":" in text:
            parts = text.split(":")
            try:
                nums = [int(p) for p in parts]
                if len(nums) == 2:
                    return (nums[0] * 60 + nums[1]) * 1000
                if len(nums) == 3:
                    return (nums[0] * 3600 + nums[1] * 60 + nums[2]) * 1000
            except ValueError:
                return 0
        try:
            val = float(text)
            if val <= 0:
                return 0
            # Values above 10_000 in a generic "duration" column are almost certainly milliseconds.
            return int(val) if val > 10_000 else int(val * 1000)
        except (TypeError, ValueError):
            return 0
    return 0


def _track_from_mapping(row: dict[str, Any], source_playlist: str = "") -> ImportedTrack | None:
    row_ci = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    title = _pick_ci(row_ci, _TITLE_KEYS)
    if not title:
        return None
    artists = _pick_ci(row_ci, _ARTIST_KEYS)
    album = _pick_ci(row_ci, _ALBUM_KEYS)
    isrc = _pick_ci(row_ci, _ISRC_KEYS).upper()
    release_date = _pick_ci(row_ci, _DATE_KEYS)
    duration_ms = _parse_duration_ms(
        _pick_ci(row_ci, _DURATION_MS_KEYS),
        _pick_ci(row_ci, _DURATION_S_KEYS),
    )
    return ImportedTrack(
        title=title,
        artists=artists,
        album=album,
        duration_ms=duration_ms,
        isrc=isrc,
        release_date=release_date,
        source_playlist=source_playlist,
    )


def _load_csv(path: Path) -> list[ImportedTrack]:
    tracks: list[ImportedTrack] = []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not isinstance(row, dict):
                continue
            item = _track_from_mapping(row)
            if item:
                tracks.append(item)
    return tracks


def _load_json(path: Path) -> list[ImportedTrack]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    tracks: list[ImportedTrack] = []

    if isinstance(data, dict):
        # Spotify GDPR Playlist*.json: {"playlists": [{"name": ..., "items": [{"track": {...}}]}]}
        if isinstance(data.get("playlists"), list):
            for pl in data["playlists"]:
                if not isinstance(pl, dict):
                    continue
                pl_name = str(pl.get("name") or "").strip()
                for entry in pl.get("items") or []:
                    if not isinstance(entry, dict):
                        continue
                    t = entry.get("track") or entry
                    if not isinstance(t, dict):
                        continue
                    title = str(t.get("trackName") or t.get("title") or t.get("name") or "").strip()
                    if not title:
                        continue
                    tracks.append(
                        ImportedTrack(
                            title=title,
                            artists=str(t.get("artistName") or t.get("artist") or "").strip(),
                            album=str(t.get("albumName") or t.get("album") or "").strip(),
                            duration_ms=_parse_duration_ms(str(t.get("duration_ms") or ""), str(t.get("duration") or "")),
                            isrc=str(t.get("isrc") or "").strip().upper(),
                            source_playlist=pl_name,
                        )
                    )
            return tracks

        # Spotify GDPR YourLibrary.json: {"tracks": [{"artist": ..., "album": ..., "track": ...}]}
        if isinstance(data.get("tracks"), list):
            for item in data["tracks"]:
                if isinstance(item, dict):
                    parsed = _track_from_mapping(item)
                    if parsed:
                        tracks.append(parsed)
            return tracks

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                parsed = _track_from_mapping(item)
                if parsed:
                    tracks.append(parsed)
    return tracks


def _load_txt(path: Path) -> list[ImportedTrack]:
    tracks: list[ImportedTrack] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if " - " in line:
            artist, title = line.split(" - ", 1)
            tracks.append(ImportedTrack(title=title.strip(), artists=artist.strip()))
        else:
            tracks.append(ImportedTrack(title=line))
    return tracks


def load_tracks(path: str | Path) -> list[ImportedTrack]:
    """Load tracks from a Spotify/Exportify CSV, Spotify GDPR JSON, or plain TXT file."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Import file not found: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix == ".json":
        return _load_json(file_path)
    if suffix == ".txt":
        return _load_txt(file_path)
    return _load_csv(file_path)
