# 04.12.26

import logging
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from VibraVid.utils import disk_cache
from VibraVid.utils.media import anime_id_map, anime_naming

logger = logging.getLogger(__name__)

_CACHE_SERVICE = "anime_grouping"
_CACHE_NAME = "external_ids"
_IDS_TTL = 30 * 24 * 3600
_MISSING_IDS_TTL = 24 * 3600
_PART_RE = re.compile(r"\s*[-:]?\s*\b(?:part|parte|cour)\s*\d+\s*$", re.IGNORECASE)
_SEASON_RE = re.compile(r"\s*[-:]?\s*(?:\b(?:season|stagione)\s*(\d+)|\b(\d+)(?:st|nd|rd|th)\s+season)\s*$", re.IGNORECASE)
_TRAILING_NUM_RE = re.compile(r"\s+(\d{1,2})\s*$")
_YEAR_RE = re.compile(r"\s*\(\d{4}\)\s*$")

_ids_lock = threading.Lock()
_ids_cache: dict[str, list] | None = None


@dataclass
class Candidate:
    """One search result as the grouping sees it. ``ref`` is the caller's own object, handed back untouched."""

    ref: Any
    name: str
    year: str | None = None
    movie: bool = False
    dub: bool = False
    mal_id: Any = None
    anilist_id: Any = None
    tmdb_tv: int | None = None
    season: int | None = None
    offset: int = 0

    @property
    def resolved(self) -> bool:
        return self.tmdb_tv is not None and self.season is not None


@dataclass
class Group:
    """Titles of one show, in season order. ``season``/``offset`` of a title the crosswalk does not know are guessed."""

    key: str
    members: list[Candidate] = field(default_factory=list)

    @property
    def tmdb_tv(self) -> int | None:
        return next((m.tmdb_tv for m in self.members if m.tmdb_tv is not None), None)

    @property
    def lead(self) -> Candidate:
        """The title the group is named after: its first season, else its first title."""
        return self.members[0]


def display_title(name: str) -> str:
    """``Vinland Saga 2 (ITA)`` -> ``Vinland Saga``: the show's name without season, part, year and language markers."""
    text = anime_naming.strip_language_suffix(name or "")
    text = _YEAR_RE.sub("", text)
    while True:
        before = text
        text = _PART_RE.sub("", text)
        text = _SEASON_RE.sub("", text)
        text = _TRAILING_NUM_RE.sub("", text)
        text = text.strip(" -:")
        if text == before:
            break
    return text or (name or "").strip()


def title_key(name: str) -> str:
    """Comparison form of ``display_title``: lowercase, no accents, no punctuation."""
    text = unicodedata.normalize("NFKD", display_title(name))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def title_season(name: str) -> int | None:
    """Season number written in a title (``Show 2``, ``Show Season 3``), None when it has none or names a part."""
    text = _YEAR_RE.sub("", anime_naming.strip_language_suffix(name or "")).strip()
    if _PART_RE.search(text):
        return None
    match = _SEASON_RE.search(text)
    if match:
        return int(match.group(1) or match.group(2))
    match = _TRAILING_NUM_RE.search(text)
    return int(match.group(1)) if match else None


def place(candidate: Candidate) -> Candidate:
    """Fill TMDB show, season and offset of a candidate from the crosswalk."""
    if not (candidate.mal_id or candidate.anilist_id):
        return candidate
    try:
        record = anime_id_map.lookup(mal_id=candidate.mal_id, anilist_id=candidate.anilist_id) or {}
    except Exception as exc:
        logger.warning(f"[anime_grouping] crosswalk lookup failed: {exc}")
        return candidate
    tv = (record.get("themoviedb_id") or {}).get("tv") if isinstance(record.get("themoviedb_id"), dict) else None
    if isinstance(tv, int):
        candidate.tmdb_tv = tv
        candidate.season, candidate.offset = anime_naming.crosswalk_placement(mal_id=candidate.mal_id, anilist_id=candidate.anilist_id)
    return candidate


def _groupable(candidate: Candidate) -> bool:
    return not candidate.movie and candidate.season != 0


def plan_groups(candidates: list[Candidate]) -> list[Group]:
    """Group placed candidates by show, keeping the order of first appearance. Every candidate is in exactly one group."""
    groups: dict[str, Group] = {}
    order: list[str] = []

    def add(key: str, candidate: Candidate) -> None:
        if key not in groups:
            groups[key] = Group(key)
            order.append(key)
        groups[key].members.append(candidate)

    unknown: list[Candidate] = []
    for index, candidate in enumerate(candidates):
        if not _groupable(candidate):
            add(f"single:{index}", candidate)
        elif candidate.resolved:
            add(f"tmdb:{candidate.tmdb_tv}:{int(candidate.dub)}", candidate)
        else:
            unknown.append(candidate)

    names: dict[tuple[str, bool], set[str]] = {}
    for key, group in groups.items():
        if key.startswith("tmdb:"):
            for member in group.members:
                names.setdefault((title_key(member.name), member.dub), set()).add(key)

    for candidate in unknown:
        known = names.get((title_key(candidate.name), candidate.dub)) or set()
        key = next(iter(known)) if len(known) == 1 else f"title:{title_key(candidate.name)}:{int(candidate.dub)}"
        add(key, candidate)

    result = []
    for key in order:
        group = groups[key]
        _assign_unknown_seasons(group)
        group.members.sort(key=lambda m: (m.season if m.season is not None else 999, m.offset, m.name))
        result.append(group)
    return result


def _assign_unknown_seasons(group: Group) -> None:
    taken = {m.season for m in group.members if m.season is not None}
    pending = sorted((m for m in group.members if m.season is None), key=lambda m: (str(m.year or ""), m.name))
    
    # A number far beyond the group's size is part of the name ("Kaiju No. 8"), not a season
    limit = max(taken, default=0) + len(group.members)
    for member in pending:
        written = title_season(member.name)
        wanted = written if written and written <= limit else (1 if not taken else None)
        if wanted is None or wanted in taken:
            wanted = max(taken, default=0) + 1
        member.season, member.offset = wanted, 0
        taken.add(wanted)


def split_selection(selection: str, members: list[tuple[int, int]]) -> dict[int, str]:
    """Spread an episode selection of one TMDB season (``*``, ``3``, ``1,4``, ``2-5``, ``13-*``) over the titles
    that make the season, given as ``(member index, offset)``: ``{member index: selection in its own numbering}``."""
    members = sorted(members, key=lambda item: item[1])
    if not members:
        return {}
    chosen: dict[int, list[str]] = {}

    def owner(number: int) -> tuple[int, int] | None:
        found = None
        for index, offset in members:
            if number > offset:
                found = (index, offset)
        return found

    for part in str(selection or "").split(","):
        part = part.strip()
        if not part:
            continue
        if part == "*":
            for index, _ in members:
                chosen.setdefault(index, []).append("*")
            continue
        if "-" in part:
            first, last = (value.strip() for value in part.split("-", 1))
            if not first.isdigit():
                continue
            if last == "*":
                start = int(first)
                for position, (index, offset) in enumerate(members):
                    following = members[position + 1][1] if position + 1 < len(members) else None
                    if following is not None and start > following:
                        continue
                    chosen.setdefault(index, []).append("*" if start <= offset + 1 else f"{start - offset}-*")
                continue
            if not last.isdigit():
                continue
            numbers = range(int(first), int(last) + 1)
        elif part.isdigit():
            numbers = [int(part)]
        else:
            continue
        for number in numbers:
            found = owner(number)
            if found:
                chosen.setdefault(found[0], []).append(str(number - found[1]))

    result = {}
    for index, parts in chosen.items():
        result[index] = "*" if "*" in parts else ",".join(dict.fromkeys(parts))
    return result


# ---- MAL/AniList ids of provider titles, kept on disk: a title's links never change ----

def _load_ids() -> dict[str, list]:
    global _ids_cache
    if _ids_cache is None:
        data = disk_cache.load(_CACHE_SERVICE, _CACHE_NAME)
        _ids_cache = data if isinstance(data, dict) else {}
    return _ids_cache


def cached_ids(key: str) -> tuple[Any, Any] | None:
    """(mal_id, anilist_id) known for a provider title, None when unknown or stale."""
    with _ids_lock:
        entry = _load_ids().get(key)
    if not isinstance(entry, list) or len(entry) != 3:
        return None
    mal_id, anilist_id, saved = entry
    ttl = _IDS_TTL if (mal_id or anilist_id) else _MISSING_IDS_TTL
    return (mal_id, anilist_id) if time.time() - float(saved or 0) < ttl else None


def remember_ids(key: str, mal_id, anilist_id) -> None:
    with _ids_lock:
        _load_ids()[key] = [mal_id, anilist_id, time.time()]


def save_ids() -> None:
    with _ids_lock:
        if _ids_cache is not None:
            try:
                disk_cache.save(_CACHE_SERVICE, _CACHE_NAME, dict(_ids_cache))
            except Exception as exc:
                logger.debug(f"[anime_grouping] could not save the ids cache: {exc}")


def resolve_ids(items: list, key_of: Callable[[Any], str], fetch: Callable[[Any], tuple], budget: float = 8.0, workers: int = 8) -> dict[str, tuple]:
    """``{key: (mal_id, anilist_id)}`` for every item whose detail page answered within ``budget`` seconds."""
    found: dict[str, tuple] = {}
    missing = []
    for item in items:
        key = key_of(item)
        hit = cached_ids(key)
        if hit is not None:
            found[key] = hit
        else:
            missing.append((key, item))

    if missing:
        def job(key, item):
            try:
                mal_id, anilist_id = fetch(item)
            except Exception as exc:
                logger.debug(f"[anime_grouping] ids of {key} unavailable: {exc}")
                return
            remember_ids(key, mal_id, anilist_id)
            found[key] = (mal_id, anilist_id)

        executor = ThreadPoolExecutor(max_workers=min(workers, len(missing)))
        try:
            futures = [executor.submit(job, key, item) for key, item in missing]
            _, pending = wait(futures, timeout=budget)
            if pending:
                logger.info(f"[anime_grouping] {len(pending)} detail pages still loading after {budget}s: grouped by name")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        save_ids()
    return dict(found)
