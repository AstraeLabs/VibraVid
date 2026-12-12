# 09.12.26

import logging
import re
import threading
from urllib.parse import unquote

from VibraVid.services._base.object import Episode, Season, SeasonManager

from . import client

logger = logging.getLogger(__name__)

_WATCH_RE = re.compile(r"watch\.plex\.tv/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:embed/|watch/)?(?P<kind>movie|show)/(?P<slug>[^/?#]+)", re.IGNORECASE)
_EPISODE_RE = re.compile(r"/season/(?P<season>\d+)/episode/(?P<episode>\d+)", re.IGNORECASE)
_METADATA_PATH_RE = re.compile(r"/library/metadata/(?P<rating_key>[0-9a-f]{24})", re.IGNORECASE)
_SEASON_TITLE_RE = re.compile(r"season\s+(\d+)", re.IGNORECASE)


def extract_watch_target(url: str) -> tuple[str, str] | None:
    """Extract ``(kind, slug)`` from a localized Plex watch URL."""
    match = _WATCH_RE.search(url or "")
    if not match:
        return None
    return match.group("kind").lower(), match.group("slug").rstrip("/")


def extract_watch_episode(url: str) -> tuple[int, int] | None:
    """Extract season and episode numbers from a watch URL."""
    match = _EPISODE_RE.search(url or "")
    if not match:
        return None
    return int(match.group("season")), int(match.group("episode"))


def extract_watch_path(url: str) -> str | None:
    """Build a Discover path from a watch URL."""
    target = extract_watch_target(url)
    if not target:
        return None
    kind, slug = target
    path = f"/{kind}/{slug}"
    episode = extract_watch_episode(url)
    if episode:
        path += f"/season/{episode[0]}/episode/{episode[1]}"
    return path


def _rating_key_from_url(url: str) -> str | None:
    """Extract a ratingKey, including from percent-encoded metadata URLs."""
    match = _METADATA_PATH_RE.search(unquote(url or ""))
    return match.group("rating_key") if match else None


def _metadata_by_identifier(identifier) -> dict | None:
    """Fetch metadata, returning None when lookup fails."""
    if not identifier:
        return None
    try:
        return client.get_metadata(str(identifier))
    except Exception as e:
        logger.debug(f"Plex metadata lookup failed for '{identifier}': {e}")
        return None


def _resolve_via_matches(url: str) -> dict | None:
    """Resolve a watch URL to canonical VOD metadata through Discover matches."""
    path = extract_watch_path(url)
    if not path:
        return None
    try:
        matches = client.get_metadata_matches(path)
    except Exception as e:
        logger.debug(f"Plex matches lookup failed for '{url}': {e}")
        return None

    for match in matches:
        key = str(match.get("key") or "").removesuffix("/children")
        for identifier in (key, match.get("ratingKey")):
            meta = _metadata_by_identifier(identifier)
            if meta:
                return meta
    return None


def _show_metadata_for_episode(episode_meta: dict, slug: str | None = None) -> dict | None:
    """Fetch the parent show metadata for an episode."""
    candidates = [episode_meta.get("grandparentRatingKey")]
    if slug:
        candidates.append(client.slug_identifier("show", slug))
    for identifier in candidates:
        meta = _metadata_by_identifier(identifier)
        if meta:
            return meta
    return None


def _children_with_retry(identifier, type_filter: int | None = None, attempts: int = 6) -> list[dict]:
    """Retry empty or failed children responses, which Plex returns intermittently."""
    for _attempt in range(attempts):
        try:
            items = client.get_children(identifier, type_filter=type_filter)
        except Exception as e:
            logger.debug(f"Plex children lookup failed for '{identifier}': {e}")
            continue
        if items:
            return items
    return []


def metadata_year(meta: dict) -> int | None:
    """Best release year available on a Plex Metadata dict."""
    year = meta.get("year")
    if year:
        try:
            return int(year)
        except (TypeError, ValueError):
            pass

    available = str(meta.get("originallyAvailableAt") or "")
    if len(available) >= 4 and available[:4].isdigit():
        return int(available[:4])
    return None


def _catalog_fields() -> dict:
    """Plex catalogue columns used by the shared results table."""
    return {
        "kind": "avod",
        "availability": "free",
        "market": (client.get_country() or "?").lower(),
    }


def entry_kwargs_from_metadata(meta: dict, url: str | None = None) -> dict:
    """Build ``Entries`` kwargs from a Plex Metadata dict (movie or show)."""
    plex_type = str(meta.get("type") or "").lower()
    entry_type = "movie" if plex_type == "movie" else "tv"
    slug = meta.get("slug") or ""
    rating_key = str(meta.get("ratingKey") or "")

    if not url:
        watch_kind = "movie" if entry_type == "movie" else "show"
        url = f"https://watch.plex.tv/{watch_kind}/{slug or rating_key}"

    return {
        "id": rating_key or client.slug_identifier(plex_type, slug),
        "name": meta.get("title") or slug or rating_key,
        "type": entry_type,
        "year": str(metadata_year(meta) or "9999"),
        "image": meta.get("thumb") or meta.get("art") or "",
        "slug": slug,
        "desc": meta.get("summary") or "",
        "url": url,
        **_catalog_fields(),
    }


def _fallback_entry(
    identifier: str,
    name: str,
    entry_type: str,
    slug: str,
    url: str,
    year: int | str = "9999",
    desc: str | None = None,
) -> dict:
    entry = {
        "id": identifier,
        "name": name,
        "type": entry_type,
        "year": str(year),
        "slug": slug,
        "url": url,
    }
    if desc is not None:
        entry["desc"] = desc
    return {**entry, **_catalog_fields()}


def resolve_title(url: str) -> dict | None:
    """Resolve a watch URL to entry fields; episode URLs map to their show."""
    target = extract_watch_target(url)
    if not target:
        return None

    kind, slug = target
    entry_type = "movie" if kind == "movie" else "tv"

    meta = _resolve_via_matches(url) or _metadata_by_identifier(_rating_key_from_url(url))
    if meta and str(meta.get("type") or "").lower() == "episode":
        show_meta = _show_metadata_for_episode(meta, slug)
        if show_meta:
            return entry_kwargs_from_metadata(show_meta, url=url)
        return _fallback_entry(
            str(meta.get("grandparentRatingKey") or client.slug_identifier("show", slug)),
            meta.get("grandparentTitle") or slug,
            "tv",
            slug,
            url,
            metadata_year(meta) or "9999",
            meta.get("summary") or "",
        )

    if not meta:
        try:
            meta = client.get_metadata(client.slug_identifier(kind, slug))
        except Exception as e:
            logger.warning(f"Could not resolve Plex URL '{url}': {e}")
            meta = None

    if meta:
        return entry_kwargs_from_metadata(meta, url=url)

    return _fallback_entry(client.slug_identifier(kind, slug), slug, entry_type, slug, url)


class GetSerieInfo:
    """Load Plex show seasons and episodes."""

    def __init__(self, url: str | None = None, slug: str | None = None, rating_key: str | None = None, series_name: str | None = None, year=None):
        self.url = url
        self.slug = slug
        self.rating_key = str(rating_key) if rating_key else None
        self.series_name = series_name
        self.year = year
        self.seasons_manager = SeasonManager()
        self._collect_lock = threading.Lock()
        self._show_meta: dict | None = None
        self.target_season: int | None = None
        self.target_episode: int | None = None

        if url:
            target = extract_watch_target(url)
            if target and not self.slug:
                self.slug = target[1]

            episode = extract_watch_episode(url)
            if episode:
                self.target_season, self.target_episode = episode

            path_match = _rating_key_from_url(url)
            if path_match and not self.rating_key:
                self.rating_key = path_match

    def _ensure_show_meta(self) -> dict:
        if self._show_meta:
            return self._show_meta

        identifiers = []
        if self.rating_key:
            identifiers.append(self.rating_key)
        if self.slug:
            identifiers.append(client.slug_identifier("show", self.slug))

        meta = None
        for identifier in identifiers:
            meta = _metadata_by_identifier(identifier)
            if meta:
                break

        if meta and str(meta.get("type") or "").lower() == "episode":
            show_meta = _show_metadata_for_episode(meta, self.slug)
            if show_meta:
                meta = show_meta

        if not meta and self.url:
            matched = _resolve_via_matches(self.url)
            if matched and str(matched.get("type") or "").lower() == "episode":
                matched = _show_metadata_for_episode(matched, self.slug)
            meta = matched

        if not meta:
            raise Exception(f"Plex show not found: {self.rating_key or self.slug}")

        self._show_meta = meta
        self.rating_key = str(meta.get("ratingKey") or self.rating_key or "")
        self.slug = meta.get("slug") or self.slug
        self.series_name = self.series_name or meta.get("title")
        if self.year in (None, "", "9999"):
            self.year = metadata_year(meta)
        return meta

    def collect_info_title(self) -> None:
        """Retrieve the season list of the show."""
        try:
            meta = self._ensure_show_meta()
            show_id = meta.get("key") or self.rating_key

            seasons = _children_with_retry(show_id, type_filter=3)
            if not seasons:
                seasons = [s for s in _children_with_retry(show_id) if str(s.get("type") or "").lower() == "season"]

            if not seasons:
                logger.error("No seasons found in Plex response")
                return

            for position, season_meta in enumerate(seasons, start=1):
                number = season_meta.get("index")
                if number is None:
                    title_match = _SEASON_TITLE_RE.search(str(season_meta.get("title") or ""))
                    number = int(title_match.group(1)) if title_match else position

                self.seasons_manager.add(
                    Season(
                        id=str(season_meta.get("ratingKey") or season_meta.get("key") or ""),
                        number=int(number),
                        name=season_meta.get("title") or f"Season {number}",
                        slug=f"season-{number}",
                    )
                )

        except Exception as e:
            logger.error(f"Error collecting series info: {e}")
            raise

    def collect_info_season(self, number_season: int) -> None:
        """Retrieve the episodes of one season."""
        try:
            season = self.seasons_manager.get_season_by_number(number_season)
            if not season:
                logger.error(f"Season {number_season} not found")
                return

            episodes = _children_with_retry(season.id)
            episodes = [ep for ep in episodes if str(ep.get("type") or "episode").lower() == "episode"]
            episodes.sort(key=lambda ep: ep.get("index") or 0)

            if not episodes:
                logger.error(f"No episodes found for season {number_season}")
                return

            for episode_meta in episodes:
                duration_ms = episode_meta.get("duration")
                duration_minutes = round(duration_ms / 60000) if duration_ms else None

                season.episodes.add(
                    Episode(
                        id=str(episode_meta.get("ratingKey") or ""),
                        name=episode_meta.get("title") or f"Episode {episode_meta.get('index')}",
                        number=episode_meta.get("index"),
                        image=episode_meta.get("thumb") or episode_meta.get("art") or "",
                        year=metadata_year(episode_meta),
                        duration=duration_minutes,
                        description=episode_meta.get("summary"),
                        key=episode_meta.get("key"),
                    )
                )

        except Exception as e:
            logger.error(f"Error collecting episodes for season {number_season}: {e}")
            raise

    def getNumberSeason(self) -> int:
        """Return the number of seasons."""
        with self._collect_lock:
            if not self.seasons_manager.seasons:
                self.collect_info_title()

        return len(self.seasons_manager.seasons)

    def getEpisodeSeasons(self, season_number: int) -> list:
        """Return episodes for one season."""
        season = self.seasons_manager.get_season_by_number(season_number)

        if not season:
            logger.error(f"Season {season_number} not found")
            return []

        with self._collect_lock:
            if not season.episodes.episodes:
                self.collect_info_season(season_number)

        return season.episodes.episodes
