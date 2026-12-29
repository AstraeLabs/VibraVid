# 25.12.26

"""StreamingCommunity metadata scraper for the current platform (streaming-communityz.life).

The old Inertia data-page JSON is gone. What the new site exposes:

  * the title page {FULL_URL}/it/titles/<tmdb_id>-<slug> carries <meta name="mid"> (the internal
    id used by every /api/* endpoint) and the season list embedded in the Next.js page payload
    (escaped JSON: \"season_number\":N,\"name\":\"Stagione N\",\"disponibili\":X,\"totali\":Y);
  * GET {FULL_URL}/api/episodi?m=<mid>&s=<n> -> {"ok": true, "episodi": [{season_number,
    episode_number, name, stream_available, runtime, foto}]};
  * GET {FULL_URL}/api/anteprima-scom?id=<mid> -> {href: "/it/titles/<tmdb_id>-<slug>"} maps the
    internal id back to the public title URL when the TMDB id is unknown.
"""

import logging
import re
import threading

from VibraVid.services._base.object import Episode, Season, SeasonManager
from VibraVid.utils.http_client import create_client, get_headers, get_with_retry

logger = logging.getLogger(__name__)

_META_MID = re.compile(r'<meta name="mid" content="(\d+)"')
_CANONICAL_TMDB = re.compile(r'rel="canonical"[^>]*titles/(\d+)-')
# The season objects are embedded in the escaped Next.js payload with a varying field
# order: match just the (number, name) pair, not the whole object.
_SEASON_PAYLOAD = re.compile(r'\\"season_number\\":(\d+),\\"name\\":\\"([^"\\]+)\\"')
_QUALITY_MARKER = re.compile(r'\\"quality\\":\\"(TS|CAM|CINEMA)\\",', re.I)

_XHR_HEADERS = {
    "accept": "*/*",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}


class GetSerieInfo:
    def __init__(
        self,
        url,
        media_id: int = None,
        series_name: str = None,
        year: int = None,
        provider_language: str = "it",
        series_display_name: str = None,
        languages: list[str] | None = None,
        tmdb_id: int | None = None,
    ):
        """
        Initialize the GetSerieInfo class for scraping title information.

        Args:
            url (str): Base URL of the streaming site (a trailing /it or /en is tolerated).
            media_id (int): The site's internal title id (as returned by the search).
            series_name (str): Slug of the title.
            tmdb_id (int): The provider's TMDB id, when known (from the search results).
            languages (list[str]): Kept for compatibility: the platform has a single catalog.
        """
        self.is_series = False
        self.headers = get_headers()
        self.url = url
        self.media_id = media_id
        self.year = year
        self.tmdb_id = tmdb_id
        self.seasons_manager = SeasonManager()
        self.provider_language = provider_language
        self.languages = languages if languages is not None else ["it"]
        # Reentrant: getNumberSeason() holds this lock while calling collect_info_title().
        self._collect_lock = threading.RLock()
        if isinstance(self.url, str) and self.url.endswith(("/it", "/en")):
            self.base_url = self.url.rsplit("/", 1)[0]
        else:
            self.base_url = self.url

        if series_name is not None:
            self.is_series = True
            self.series_name = series_name  # slug, used for URL building
            self.series_display_name = series_display_name if series_display_name is not None else series_name

        self.title_info: dict | None = None

    # ── Internal id -> public title URL ─────────────────────────────────────
    def _resolve_title_href(self) -> str:
        """Return the public title path (/it/titles/<tmdb_id>-<slug>)."""
        if self.tmdb_id and getattr(self, "series_name", None):
            return f"/it/titles/{self.tmdb_id}-{self.series_name}"
        # Unknown TMDB id: ask the preview API (it maps the internal id to the href).
        try:
            with create_client(headers=self.headers) as client:
                response = get_with_retry(
                    client,
                    f"{self.base_url}/api/anteprima-scom?id={self.media_id}&v=2",
                    retries=1,
                    headers={"referer": self.base_url + "/", **_XHR_HEADERS},
                )
            response.raise_for_status()
            href = (response.json() or {}).get("href")
            if href:
                return href
        except Exception as e:
            logger.warning(f"anteprima-scom did not resolve the title id {self.media_id}: {e}")
        if getattr(self, "series_name", None):
            return f"/it/titles/0-{self.series_name}"
        return ""

    def _fetch_title_page(self) -> str:
        href = self._resolve_title_href()
        if not href:
            raise RuntimeError("No title URL could be built for this entry")
        with create_client(headers=self.headers) as client:
            response = get_with_retry(client, f"{self.base_url}{href}", retries=1)
        response.raise_for_status()
        return response.text

    # ── Title info + seasons ─────────────────────────────────────────────────
    def collect_info_title(self) -> None:
        """
        Retrieve the title page: internal id, TMDB id, quality markers and the season list.
        """
        with self._collect_lock:
            html = self._fetch_title_page()

            mid = _META_MID.search(html)
            if mid and self.media_id is None:
                self.media_id = int(mid.group(1))

            canonical = _CANONICAL_TMDB.search(html)
            quality = _QUALITY_MARKER.search(html)
            self.title_info = {
                "tmdb_id": self.tmdb_id or (int(canonical.group(1)) if canonical else None),
                "quality": (quality.group(1).upper() if quality else ""),
            }

            seen = set()
            for number, name in _SEASON_PAYLOAD.findall(html):
                number = int(number)
                if number in seen:
                    continue
                seen.add(number)
                self.seasons_manager.add(
                    Season(
                        id=number,
                        number=number,
                        name=name or f"Season {number}",
                        slug=str(number),
                        catalog_ids={"it": number},
                    )
                )
            if seen:
                self.is_series = True
            logger.info(f"Title {self.media_id}: {len(seen)} season(s) found")

    def get_quality(self) -> str:
        """Return the quality label (e.g. 'TS', 'CAM') for this title, '' when unknown."""
        if not getattr(self, "title_info", None):
            try:
                self.collect_info_title()
            except Exception:
                return ""
        return str((getattr(self, "title_info", None) or {}).get("quality") or "")

    def is_cam(self) -> bool:
        """Return True if this title is a TS/CAM/Cinema release."""
        return self.get_quality() in {"TS", "CAM", "CINEMA"}

    def get_tmdb_id(self) -> int | None:
        """Return the provider's own TMDB id for this title, if it supplies one."""
        if not getattr(self, "title_info", None):
            try:
                self.collect_info_title()
            except Exception:
                return None
        tmdb_id = (getattr(self, "title_info", None) or {}).get("tmdb_id")
        return int(tmdb_id) if tmdb_id else None

    # ── Episodes ─────────────────────────────────────────────────────────────
    def collect_info_season(self, number_season: int) -> None:
        """
        Retrieve the episode list of a season from /api/episodi.

        Args:
            number_season (int): Season number to fetch episodes for
        """
        season = self.seasons_manager.get_season_by_number(number_season)
        if not season:
            logger.error(f"Season {number_season} not found")
            return

        try:
            with create_client(headers=self.headers) as client:
                response = get_with_retry(
                    client,
                    f"{self.base_url}/api/episodi?m={self.media_id}&s={number_season}",
                    retries=1,
                    headers={"referer": self.base_url + "/", **_XHR_HEADERS},
                )
            response.raise_for_status()
            data = response.json() or {}
            if not data.get("ok"):
                logger.warning(f"The site reported no episodes for season {number_season}")
                return
            episodes = data.get("episodi") or []
        except Exception as e:
            logger.error(f"Error collecting episodes for season {number_season}: {e}")
            raise

        season.episodes.episodes.clear()
        for ep in episodes:
            number = ep.get("episode_number")
            if number is None:
                continue
            season.episodes.add(
                Episode(
                    id=number,
                    video_id=number,
                    number=number,
                    name=ep.get("name") or f"Episodio {number}",
                    duration=ep.get("runtime"),
                    image=ep.get("foto") or None,
                    provider_language="it",
                    catalog_episodes={"it": number},
                    language="it",
                )
            )
        logger.info(f"Season {number_season}: {len(season.episodes.episodes)} episodes")

    # ------------- FOR GUI -------------
    def getNumberSeason(self) -> int:
        """Get the total number of seasons available for the series."""
        with self._collect_lock:
            if not self.seasons_manager.seasons:
                self.collect_info_title()
        return len(self.seasons_manager.seasons)

    def getEpisodeSeasons(self, season_number: int) -> list:
        """Get all episodes for a specific season."""
        season = self.seasons_manager.get_season_by_number(season_number)
        if not season:
            logger.error(f"Season {season_number} not found")
            return []
        with self._collect_lock:
            if not season.episodes.episodes:
                self.collect_info_season(season_number)
        return list(season.episodes.episodes)
