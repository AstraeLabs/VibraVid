# 17.12.26

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from .parser import ImportedTrack

logger = logging.getLogger(__name__)

MIN_SCORE = 0.50
_NOISE_TOKENS = {"explicit", "clean", "original", "mix"}


def normalize_text(s: str) -> str:
    """Lowercase, strip diacritics, drop feat./ft. tags and common noise tokens."""
    s = (s or "").lower().strip()
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"\s*[\(\[](feat|ft)\.?[^\)\]]*[\)\]]", "", s, flags=re.I)
    s = re.sub(r"\s+(feat|ft)\.?\s+[^,\-]+", "", s, flags=re.I)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    tokens = [t for t in s.split() if t not in _NOISE_TOKENS]
    return " ".join(tokens) if tokens else s


def jaccard_similarity(a: str, b: str) -> float:
    wa, wb = set(a.split()), set(b.split())
    if not wa and not wb:
        return 1.0
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def first_artist(raw: str) -> str:
    return raw.split(";")[0].strip() if raw else ""


def artist_score(imported_artists: str, candidate: dict[str, Any]) -> float:
    """Artist match in [0, 1]: 1.0 if the first artist is contained in the candidate artist, else token Jaccard."""
    first_a = normalize_text(first_artist(imported_artists))
    if not first_a:
        return 1.0
    res_a = normalize_text(str(candidate.get("artist") or ""))
    if first_a in res_a:
        return 1.0
    return jaccard_similarity(first_a, res_a)


def score_candidate(track: ImportedTrack, candidate: dict[str, Any]) -> float:
    """Combined match score in [0, 1] (exact ISRC = 1.0; else 0.55 title + 0.40 artist + 0.05 duration)."""
    cand_isrc = str(candidate.get("isrc") or "").strip().upper()
    if track.isrc and cand_isrc and track.isrc == cand_isrc:
        return 1.0

    t_score = jaccard_similarity(normalize_text(track.title), normalize_text(str(candidate.get("title") or "")))
    a_score = artist_score(track.artists, candidate)

    d_score = 0.0
    res_dur_s = candidate.get("duration") or 0
    if track.duration_ms > 0 and res_dur_s > 0:
        diff_s = abs(track.duration_ms / 1000.0 - float(res_dur_s))
        if diff_s <= 3:
            d_score = 1.0
        elif diff_s <= 10:
            d_score = 0.5

    return t_score * 0.55 + a_score * 0.40 + d_score * 0.05


def find_best_match(
    track: ImportedTrack,
    search_fn: Callable[[str], list[dict[str, Any]]],
    *,
    lookup_isrc: Callable[[str], dict[str, Any] | None] | None = None,
    min_score: float = MIN_SCORE,
) -> tuple[dict[str, Any] | None, float]:
    """Find the best candidate matching *track*.

    Each candidate dict returned by *search_fn* / *lookup_isrc* should include:
    `id`, `title`, `artist`, and optionally `album`, `duration` (seconds), `isrc`, `raw`.
    """
    if not track.title and not track.isrc:
        return None, 0.0

    if lookup_isrc and track.isrc:
        try:
            exact = lookup_isrc(track.isrc)
            if isinstance(exact, dict) and exact.get("id"):
                return exact, 1.0
        except Exception as exc:
            logger.debug(f"[music_import] ISRC lookup error for {track.isrc}: {exc}")

    if not track.title:
        return None, 0.0

    primary = f"{track.title} {first_artist(track.artists)}".strip()
    queries = [primary] if primary == track.title else [primary, track.title]

    all_results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for q in queries:
        try:
            results = search_fn(q) or []
            for r in results:
                cid = str(r.get("id") or "")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    all_results.append(r)
        except Exception as exc:
            logger.debug(f"[music_import] Search error for {q!r}: {exc}")
        if all_results:
            break

    best: dict[str, Any] | None = None
    best_score = min_score
    for cand in all_results:
        if track.artists and artist_score(track.artists, cand) == 0.0:
            continue
        score = score_candidate(track, cand)
        if score > best_score:
            best_score = score
            best = cand

    return best, best_score
