# 04.12.26

"""AnimeUnity/AnimeWorld in the GUI: one search result per show with its seasons, numbered like the library (#793).

A group is a normal ``Entries`` whose ``raw_data["anime_group"]`` lists the provider titles it is made of, each with
its TMDB season and episode offset. Seasons and episodes of a group use TMDB numbering, the same the downloader
writes to disk; a download is split back into the provider titles and their own episode numbers. Only the GUI
search builds groups: ``search()`` itself, used by ARR, still returns one entry per provider title.
"""

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from VibraVid.utils.media import anime_grouping, anime_naming

from .base import Entries, Episode, Season

logger = logging.getLogger(__name__)

GROUP_FIELD = "anime_group"
_FRESH_MEMBERS_TTL = 600
_fresh_members: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_fresh_lock = threading.Lock()


def group_of(media_item: Entries) -> dict | None:
    """The group description of a grouped search result, None for a single provider title."""
    raw = media_item.raw_data if isinstance(media_item.raw_data, dict) else {}
    group = raw.get(GROUP_FIELD)
    return group if isinstance(group, dict) and isinstance(group.get("members"), list) and group["members"] else None


def _member_id(member: dict) -> str:
    raw = member.get("raw") or {}
    return str(raw.get("url") or raw.get("id") or raw.get("slug") or member.get("name"))


class AnimeGroupingMixin:
    """Grouping, group seasons/downloads and library numbering shared by the AnimeUnity and AnimeWorld adapters."""

    # ---- per-provider hooks ----
    def _anime_ids_key(self, item: Entries) -> str:
        raise NotImplementedError

    def _anime_fetch_ids(self, item: Entries) -> tuple[Any, Any]:
        raise NotImplementedError

    def _anime_is_dub(self, item: Entries) -> bool:
        return False

    def _anime_member(self, raw: dict) -> Entries:
        raise NotImplementedError

    def _anime_episode_numbers(self, member: Entries) -> list[int]:
        raise NotImplementedError

    # ---- ids ----
    def _anime_ids(self, item: Entries, fetch: bool = True) -> tuple[Any, Any]:
        raw = item.raw_data if isinstance(item.raw_data, dict) else {}
        if raw.get("mal_id") or raw.get("anilist_id"):
            return raw.get("mal_id"), raw.get("anilist_id")
        cached = anime_grouping.cached_ids(self._anime_ids_key(item))
        if cached is not None or not fetch:
            return cached or (None, None)
        found = anime_grouping.resolve_ids([item], self._anime_ids_key, self._anime_fetch_ids).get(self._anime_ids_key(item))
        return found or (None, None)

    # ---- search ----
    def group_search_results(self, items: list[Entries]) -> list[Entries]:
        """``items`` with the titles of one show merged into one result; anything unexpected keeps them as they are."""
        try:
            series = [item for item in items if not item.is_movie]
            ids = anime_grouping.resolve_ids(series, self._anime_ids_key, self._anime_fetch_ids) if series else {}
            candidates = []
            for item in items:
                raw = item.raw_data if isinstance(item.raw_data, dict) else None
                mal_id, anilist_id = (raw or {}).get("mal_id"), (raw or {}).get("anilist_id")
                if not (mal_id or anilist_id) and not item.is_movie:
                    mal_id, anilist_id = ids.get(self._anime_ids_key(item)) or (None, None)
                    if raw is not None and (mal_id or anilist_id):
                        raw["mal_id"], raw["anilist_id"] = mal_id, anilist_id  # the downloader then skips the detail page
                candidates.append(anime_grouping.place(anime_grouping.Candidate(
                    ref=item, name=item.name or "", year=str(item.year or "") or None, movie=item.is_movie,
                    dub=self._anime_is_dub(item), mal_id=mal_id, anilist_id=anilist_id,
                )))
            groups = anime_grouping.plan_groups(candidates)
        except Exception as exc:
            logger.warning(f"[{self.site_name}] grouping of the search results failed: {exc}")
            return items
        return [group.lead.ref if len(group.members) == 1 else self._anime_group_entry(group) for group in groups]

    def _anime_group_entry(self, group: anime_grouping.Group) -> Entries:
        lead = group.lead
        item: Entries = lead.ref
        name = item.name if (lead.season == 1 and not lead.offset) else anime_grouping.display_title(item.name)
        name = anime_naming.strip_language_suffix(name)
        if lead.dub:
            name = f"{name} (ITA)"
        members = [
            {"raw": member.ref.raw_data or {}, "name": member.ref.name, "season": member.season, "offset": member.offset, "resolved": member.resolved}
            for member in group.members
        ]
        seasons = sorted({member.season for member in group.members})
        return Entries(
            name=name,
            type="tv",
            slug=item.slug,
            id=f"group-{group.key}",
            poster=item.poster,
            year=item.year,
            provider_language=item.provider_language,
            catalog_languages=item.catalog_languages,
            tmdb_id=str(group.tmdb_tv) if group.tmdb_tv else item.tmdb_id,
            raw_data={GROUP_FIELD: {"key": group.key, "query": anime_grouping.display_title(item.name), "dub": lead.dub, "members": members}},
            desc=", ".join(f"S{season}" for season in seasons),
        )

    def _anime_group_members(self, group: dict) -> list[dict]:
        """Titles of a group, adding the seasons published after the search was made."""
        members = [m for m in group["members"] if isinstance(m, dict) and isinstance(m.get("raw"), dict)]
        cache_key = (self.site_name, str(group.get("key")))
        with _fresh_lock:
            hit = _fresh_members.get(cache_key)
        if hit and time.monotonic() - hit[0] < _FRESH_MEMBERS_TTL:
            fresh = hit[1]
        else:
            fresh = []
            try:
                for entry in self.group_search_results(self.search(group.get("query") or members[0]["name"])):
                    found = group_of(entry)
                    if found and found.get("key") == group.get("key"):
                        fresh = found["members"]
                        break
            except Exception as exc:
                logger.info(f"[{self.site_name}] could not look for new seasons of {group.get('query')}: {exc}")
            with _fresh_lock:
                _fresh_members[cache_key] = (time.monotonic(), fresh)
        if fresh:
            known = {_member_id(m) for m in fresh}
            members = list(fresh) + [m for m in members if _member_id(m) not in known]
        return sorted(members, key=lambda m: (int(m.get("season") or 0), int(m.get("offset") or 0)))

    def _anime_scraper_episodes(self, member: dict) -> list[int]:
        try:
            return self._anime_episode_numbers(self._anime_member(member["raw"]))
        except Exception as exc:
            logger.warning(f"[{self.site_name}] episodes of {member.get('name')} unavailable: {exc}")
            return []

    def group_series_metadata(self, media_item: Entries) -> list[Season] | None:
        """Seasons of a group in TMDB numbering: the parts of a season follow each other."""
        members = self._anime_group_members(group_of(media_item))
        with ThreadPoolExecutor(max_workers=min(6, len(members))) as pool:
            numbers = list(pool.map(self._anime_scraper_episodes, members))

        seasons: dict[int, dict[int, Episode]] = {}
        for index, (member, provider_numbers) in enumerate(zip(members, numbers, strict=True)):
            season = int(member.get("season") or 1)
            offset = int(member.get("offset") or 0)
            for number in provider_numbers:
                episodes = seasons.setdefault(season, {})
                episodes.setdefault(number + offset, Episode(number=number + offset, name=f"Episodio {number + offset}", id=f"{index}:{number}"))
        return [
            Season(number=season, episodes=[episodes[n] for n in sorted(episodes)], name=f"Stagione {season}")
            for season, episodes in sorted(seasons.items())
        ] or None

    def _anime_group_folder(self, members: list[dict]) -> tuple[str, Any]:
        """(title, year) of the show's folder, for the titles the crosswalk does not know."""
        for member in members:
            raw = member.get("raw") or {}
            if member.get("resolved") and (raw.get("mal_id") or raw.get("anilist_id")):
                identity = anime_naming.canonical_identity(mal_id=raw.get("mal_id"), anilist_id=raw.get("anilist_id"))
                if identity:
                    return identity
        lead = members[0]
        return anime_grouping.display_title(lead.get("name") or ""), (lead.get("raw") or {}).get("year")

    def group_start_download(self, media_item: Entries, season: str | None = None, episodes: str | None = None) -> bool:
        """Download a selection of one TMDB season of a group, title by title in their own numbering."""
        members = self._anime_group_members(group_of(media_item))
        wanted = str(season) if season not in (None, "") else None
        in_season = [(index, int(m.get("offset") or 0)) for index, m in enumerate(members) if wanted is None or str(m.get("season")) == wanted]
        plan = anime_grouping.split_selection(episodes or "*", in_season)
        if not plan:
            logger.warning(f"[{self.site_name}] nothing to download for season {season} episodes {episodes} of {media_item.name}")
            return False

        folder = None
        if any(not members[index].get("resolved") for index in plan):
            folder = self._anime_group_folder(members)

        search_fn = self._get_search_fn()
        for index, _offset in sorted(in_season, key=lambda item: item[1]):
            if index not in plan:
                continue
            member = members[index]
            direct_item = dict(member["raw"])
            if folder and not member.get("resolved"):
                direct_item["series_folder"] = [folder[0], folder[1]]
            selections = {"episode": plan[index], "season": str(member.get("season") or 1)}
            scrape_serie = self.get_cached_scraper(self._anime_member(member["raw"]))
            search_fn(direct_item=direct_item, selections=selections, scrape_serie=scrape_serie)
        return True

    # ---- library numbering ----
    def library_lookup(self, media_item: Entries) -> tuple[str, Callable[[frozenset], frozenset]]:
        """Library folder of a title and the map of its (season, episode) on disk to the numbering shown in the GUI."""
        group = group_of(media_item)
        if group:
            members = [m for m in group["members"] if isinstance(m, dict)]
            title, year = self._anime_group_folder(members) if members else (media_item.name, None)
            return (f"{title} ({year})" if year else title), (lambda owned: owned)

        mal_id, anilist_id = self._anime_ids(media_item)
        placement = anime_naming.resolve_placement(
            media_item.name, mal_id=mal_id, anilist_id=anilist_id, tmdb_id=media_item.tmdb_id, fallback_year=media_item.year,
        )
        name = f"{placement.series_name} ({placement.series_year})" if placement.series_year else placement.series_name
        if placement.season == 0 and not placement.offset:
            return name, (lambda owned: frozenset())  # S00 numbers are given at download time: nothing to match

        def to_display(owned: frozenset) -> frozenset:
            return frozenset(
                (1, episode - placement.offset)
                for season, episode in owned
                if season == placement.season and episode > placement.offset
            )

        return name, to_display
