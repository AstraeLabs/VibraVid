# 11.12.26

from __future__ import annotations

import logging
import re
import threading
from urllib.parse import quote

from VibraVid.provider.imdb import imdb_client
from VibraVid.provider.tmdb import tmdb_client
from VibraVid.services._base.object import Entries, Episode, Season, SeasonManager
from VibraVid.utils.http_client import create_client, get_userAgent

from .client import get_base_url, get_client

logger = logging.getLogger(__name__)

_VIDFAST_URL_RE = re.compile(
    r"https?://(?:www\.)?vidfast\.[a-z0-9.-]+/(movie|tv)/([A-Za-z0-9_-]+)(?:/(\d+)/(\d+))?",
    re.IGNORECASE,
)
_DIRECT_ID_RE = re.compile(r"^(?:(movie|tv|tmdb)\s*:\s*)?(tt\d{5,10}|\d{1,10})$", re.IGNORECASE)
_CINEMETA_BASE = "https://v3-cinemeta.strem.io"


def _year_str(raw) -> str | None:
    if raw is None:
        return None
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(raw))
    return m.group(1) if m else None


def _resolve_direct_query(query: str) -> list[Entries]:
    """Handle direct VidFast URLs or IMDb/TMDB IDs (e.g. `https://vidfast.vc/movie/550`, `tt0137523`, `movie:550`, `tv:1399`)."""
    q = query.strip()
    base_url = get_base_url()

    m_url = _VIDFAST_URL_RE.search(q)
    if m_url:
        kind = m_url.group(1).lower()
        media_id = m_url.group(2)
        season = m_url.group(3)
        episode = m_url.group(4)
        return [_entry_from_direct_id(kind, media_id, base_url, season=season, episode=episode)]

    m_id = _DIRECT_ID_RE.match(q)
    if not m_id:
        return []

    prefix = (m_id.group(1) or "").lower()
    raw_id = m_id.group(2)
    if raw_id.lower().startswith("tt"):
        node = imdb_client.get_title(raw_id) or {}
        title = ((node.get("titleText") or {}).get("text")) or raw_id
        year = _year_str((node.get("releaseYear") or {}).get("year"))
        image = (node.get("primaryImage") or {}).get("url")
        if prefix in ("movie", "tv"):
            kind = prefix
        else:
            # Infer movie vs tv via Cinemeta or IMDb ongoing check
            ongoing = imdb_client.is_ongoing(raw_id)
            kind = "tv" if ongoing is not None else "movie"
        return [
            Entries(
                id=raw_id,
                name=title,
                type=kind,
                year=year,
                image=image,
                url=f"{base_url}/{kind}/{raw_id}",
            )
        ]

    # Numeric TMDB ID
    if prefix == "tv":
        return [_entry_from_direct_id("tv", raw_id, base_url)]
    if prefix == "movie":
        return [_entry_from_direct_id("movie", raw_id, base_url)]

    # Bare numeric or `tmdb:<id>`: probe movie first, then tv
    if tmdb_client.api_key:
        for kind in ("movie", "tv"):
            data = tmdb_client._make_request(f"{kind}/{raw_id}", {"language": "it-IT"})
            if data and (data.get("title") or data.get("name")):
                return [
                    Entries(
                        id=str(raw_id),
                        tmdb_id=int(raw_id),
                        name=data.get("title") or data.get("name"),
                        type=kind,
                        year=_year_str(data.get("release_date") or data.get("first_air_date")),
                        image=tmdb_client._image_url(data.get("poster_path"), "w500"),
                        url=f"{base_url}/{kind}/{raw_id}",
                    )
                ]
    return [_entry_from_direct_id("movie", raw_id, base_url)]


def _entry_from_direct_id(
    kind: str, media_id: str, base_url: str, season: str | None = None, episode: str | None = None
) -> Entries:
    title = media_id
    year = None
    image = None
    tmdb_id = int(media_id) if media_id.isdigit() else None

    if tmdb_id and tmdb_client.api_key:
        data = tmdb_client._make_request(f"{kind}/{tmdb_id}", {"language": "it-IT"})
        if data:
            title = data.get("title") or data.get("name") or title
            year = _year_str(data.get("release_date") or data.get("first_air_date"))
            image = tmdb_client._image_url(data.get("poster_path"), "w500")
    elif media_id.lower().startswith("tt"):
        node = imdb_client.get_title(media_id) or {}
        title = ((node.get("titleText") or {}).get("text")) or title
        year = _year_str((node.get("releaseYear") or {}).get("year"))
        image = (node.get("primaryImage") or {}).get("url")
    else:
        try:
            vf = get_client()
            _, html = vf.fetch_embed_html(kind, media_id, int(season or 1) if kind == "tv" else None, int(episode or 1) if kind == "tv" else None)
            meta = vf.parse_embed_metadata(html)
            title = meta.get("title") or title
            image = meta.get("poster") or image
        except Exception:
            pass

    return Entries(
        id=str(media_id),
        tmdb_id=tmdb_id,
        name=title,
        type=kind,
        year=year,
        image=image,
        url=f"{base_url}/{kind}/{media_id}",
    )


def _search_via_tmdb(query: str) -> list[Entries]:
    if not tmdb_client.api_key:
        return []
    data = tmdb_client._make_request("search/multi", {"query": query, "language": "it-IT", "include_adult": False})
    results = data.get("results") or []
    if not results:
        data = tmdb_client._make_request("search/multi", {"query": query, "language": "en-US", "include_adult": False})
        results = data.get("results") or []

    base_url = get_base_url()
    entries: list[Entries] = []
    for item in results:
        mtype = item.get("media_type")
        if mtype not in ("movie", "tv"):
            continue
        tid = item.get("id")
        title = item.get("title") or item.get("name")
        if not tid or not title:
            continue
        year = _year_str(item.get("release_date") or item.get("first_air_date"))
        image = tmdb_client._image_url(item.get("poster_path"), "w500") if item.get("poster_path") else None
        entries.append(
            Entries(
                id=str(tid),
                tmdb_id=int(tid),
                name=title,
                type=mtype,
                year=year,
                image=image,
                url=f"{base_url}/{mtype}/{tid}",
            )
        )
    return entries


def _search_via_imdb(query: str) -> list[Entries]:
    """Keyless search using VibraVid's IMDb GraphQL client + IMDb public suggestion endpoint."""
    base_url = get_base_url()
    entries: list[Entries] = []
    seen: set[str] = set()

    # 1) IMDb public suggestion endpoint (fast, ranked by relevance, mixes movie + tv)
    try:
        first_ch = re.sub(r"[^a-z0-9]", "", query.lower())[:1] or "a"
        sug_url = f"https://v3.sg.media-imdb.com/suggestion/{first_ch}/{quote(query.strip())}.json"
        with create_client(headers={"User-Agent": get_userAgent()}) as client:
            resp = client.get(sug_url, timeout=12)
        if resp.status_code == 200:
            for item in (resp.json() or {}).get("d") or []:
                iid = str(item.get("id") or "")
                qid = str(item.get("qid") or "").lower()
                if not iid.startswith("tt") or iid in seen:
                    continue
                if qid in ("movie", "tvmovie"):
                    mtype = "movie"
                elif qid in ("tvseries", "tvminiseries"):
                    mtype = "tv"
                else:
                    continue
                title = str(item.get("l") or "").strip()
                if not title:
                    continue
                seen.add(iid)
                image = (item.get("i") or {}).get("imageUrl") if isinstance(item.get("i"), dict) else None
                entries.append(
                    Entries(
                        id=iid,
                        name=title,
                        type=mtype,
                        year=_year_str(item.get("y")),
                        image=image,
                        url=f"{base_url}/{mtype}/{iid}",
                    )
                )
    except Exception as exc:
        logger.debug(f"[VidFast] IMDb suggest search failed: {exc}")

    # 2) Supplement / fallback with IMDb GraphQL search_titles (handles non-ASCII / broader queries)
    if len(entries) < 5:
        for mtype in ("movie", "tv"):
            try:
                for node in imdb_client.search_titles(query, mtype) or []:
                    iid = str(node.get("id") or "")
                    title = ((node.get("titleText") or {}).get("text") or "").strip()
                    if not iid.startswith("tt") or not title or iid in seen:
                        continue
                    seen.add(iid)
                    entries.append(
                        Entries(
                            id=iid,
                            name=title,
                            type=mtype,
                            year=_year_str((node.get("releaseYear") or {}).get("year")),
                            image=(node.get("primaryImage") or {}).get("url"),
                            url=f"{base_url}/{mtype}/{iid}",
                        )
                    )
            except Exception as exc:
                logger.debug(f"[VidFast] IMDb GraphQL search ({mtype}) failed: {exc}")

    return entries


def search_vidfast(query: str) -> list[Entries]:
    """Search titles for VidFast (direct URL/ID, TMDB if configured, otherwise keyless IMDb)."""
    direct = _resolve_direct_query(query)
    if direct:
        return direct

    entries = _search_via_tmdb(query)
    if entries:
        return entries

    return _search_via_imdb(query)


def _cinemeta_series_episodes(imdb_id: str) -> dict[int, list[dict]]:
    """Fetch season -> episode list for an IMDb series ID via Cinemeta (free, keyless)."""
    url = f"{_CINEMETA_BASE}/meta/series/{imdb_id}.json"
    with create_client(headers={"User-Agent": get_userAgent()}) as client:
        resp = client.get(url, timeout=15)
    resp.raise_for_status()
    meta = (resp.json() or {}).get("meta") or {}
    videos = meta.get("videos") or []

    by_season: dict[int, list[dict]] = {}
    for vid in videos:
        s_num = vid.get("season")
        e_num = vid.get("episode") if vid.get("episode") is not None else vid.get("number")
        if s_num is None or e_num is None:
            continue
        s_int = int(s_num)
        e_int = int(e_num)
        if s_int <= 0 or e_int <= 0:
            continue
        by_season.setdefault(s_int, []).append(
            {
                "id": f"{imdb_id}:{s_int}:{e_int}",
                "number": e_int,
                "name": str(vid.get("name") or vid.get("title") or f"Episode {e_int}").strip(),
                "description": vid.get("overview") or vid.get("description"),
                "poster": vid.get("thumbnail"),
            }
        )
    for s_int in by_season:
        by_season[s_int].sort(key=lambda ep: ep["number"])
    return by_season


def _imdb_graphql_seasons(imdb_id: str) -> list[int]:
    query = f'query VibraSeasons {{ title(id: "{imdb_id}") {{ episodes {{ seasons {{ number }} }} }} }}'
    data = imdb_client.graphql("VibraSeasons", query) or {}
    seasons = (((data.get("title") or {}).get("episodes") or {}).get("seasons")) or []
    nums = []
    for item in seasons:
        raw = item.get("number")
        if raw is not None and str(raw).isdigit() and int(raw) > 0:
            nums.append(int(raw))
    return sorted(set(nums))


def _imdb_graphql_season_episodes(imdb_id: str, season_num: int) -> list[dict]:
    query = (
        f'query VibraSeasonEps {{ title(id: "{imdb_id}") {{ '
        f'episodes {{ episodes(first: 250, filter: {{includeSeasons: ["{int(season_num)}"]}}) {{ '
        f"edges {{ node {{ id titleText {{ text }} plot {{ plotText {{ plainText }} }} "
        f"primaryImage {{ url }} runtime {{ seconds }} "
        f"series {{ displayableEpisodeNumber {{ episodeNumber {{ episodeNumber }} }} }} }} }} }} }} }} }}"
    )
    data = imdb_client.graphql("VibraSeasonEps", query) or {}
    edges = ((((data.get("title") or {}).get("episodes") or {}).get("episodes")) or {}).get("edges") or []
    out: list[dict] = []
    for idx, edge in enumerate(edges, start=1):
        node = edge.get("node") or {}
        ep_raw = ((((node.get("series") or {}).get("displayableEpisodeNumber")) or {}).get("episodeNumber") or {}).get("episodeNumber")
        ep_num = int(ep_raw) if ep_raw is not None and str(ep_raw).isdigit() else idx
        secs = (node.get("runtime") or {}).get("seconds") or 0
        out.append(
            {
                "id": node.get("id") or f"{imdb_id}:{season_num}:{ep_num}",
                "number": ep_num,
                "name": ((node.get("titleText") or {}).get("text") or f"Episode {ep_num}").strip(),
                "description": ((node.get("plot") or {}).get("plotText") or {}).get("plainText"),
                "duration": round(secs / 60) if secs else 0,
                "poster": (node.get("primaryImage") or {}).get("url"),
            }
        )
    out.sort(key=lambda ep: ep["number"])
    return out


class GetSerieInfo:
    """Collect seasons and episodes for a VidFast TV series (TMDB when configured, else Cinemeta/IMDb)."""

    def __init__(self, media_id: str, series_name: str, year: str | None = None, tmdb_id: int | None = None):
        self.media_id = str(media_id).strip()
        self.series_name = series_name
        self.year = year
        self.tmdb_id = tmdb_id or (int(self.media_id) if self.media_id.isdigit() else None)
        self.imdb_id: str | None = self.media_id if self.media_id.lower().startswith("tt") else None
        self.seasons_manager = SeasonManager()
        self._episodes_cache: dict[int, list[dict]] = {}
        self._collect_lock = threading.Lock()

    def _resolve_imdb_id_for_series(self) -> str | None:
        if self.imdb_id:
            return self.imdb_id
        # Resolve IMDb ID via IMDb title search when user supplied a numeric TMDB ID without TMDB_API_KEY
        try:
            year_int = int(self.year) if self.year and str(self.year).isdigit() else None
            matches = imdb_client.search_titles(self.series_name, "tv", year_int) or imdb_client.search_titles(self.series_name, "tv")
            if matches and matches[0].get("id"):
                self.imdb_id = str(matches[0]["id"])
                return self.imdb_id
        except Exception as exc:
            logger.debug(f"[VidFast] Could not resolve IMDb ID for '{self.series_name}': {exc}")
        return None

    def collect_info_title(self) -> None:
        # 1) TMDB path (when TMDB ID + TMDB_API_KEY available)
        if self.tmdb_id and tmdb_client.api_key:
            details = tmdb_client._make_request(f"tv/{self.tmdb_id}", {"language": "it-IT"})
            if details:
                if details.get("name"):
                    self.series_name = details["name"]
                if not self.year:
                    self.year = _year_str(details.get("first_air_date"))
                for s in details.get("seasons") or []:
                    s_num = s.get("season_number")
                    if s_num is None or int(s_num) <= 0:
                        continue
                    self.seasons_manager.add(
                        Season(
                            id=f"season-{int(s_num)}",
                            number=int(s_num),
                            name=s.get("name") or f"Season {int(s_num)}",
                            slug=f"season-{int(s_num)}",
                        )
                    )
                if self.seasons_manager.seasons:
                    return

        # 2) Keyless Cinemeta path (single fast call returns all seasons + episodes!)
        imdb_id = self._resolve_imdb_id_for_series()
        if imdb_id:
            try:
                by_season = _cinemeta_series_episodes(imdb_id)
                if by_season:
                    self._episodes_cache = by_season
                    for s_num in sorted(by_season.keys()):
                        self.seasons_manager.add(
                            Season(
                                id=f"season-{s_num}",
                                number=s_num,
                                name=f"Season {s_num}",
                                slug=f"season-{s_num}",
                            )
                        )
                    return
            except Exception as exc:
                logger.debug(f"[VidFast] Cinemeta metadata lookup failed for {imdb_id}: {exc}")

            # 3) IMDb GraphQL fallback
            try:
                for s_num in _imdb_graphql_seasons(imdb_id):
                    self.seasons_manager.add(
                        Season(
                            id=f"season-{s_num}",
                            number=s_num,
                            name=f"Season {s_num}",
                            slug=f"season-{s_num}",
                        )
                    )
                if self.seasons_manager.seasons:
                    return
            except Exception as exc:
                logger.debug(f"[VidFast] IMDb GraphQL seasons lookup failed for {imdb_id}: {exc}")

    def collect_info_season(self, number_season: int) -> None:
        season = self.seasons_manager.get_season_by_number(number_season)
        if not season:
            return

        # 1) Already loaded from Cinemeta
        if number_season in self._episodes_cache:
            for ep in self._episodes_cache[number_season]:
                season.episodes.add(
                    Episode(
                        id=ep["id"],
                        number=ep["number"],
                        name=ep["name"],
                        description=ep.get("description"),
                        duration=ep.get("duration") or 0,
                        poster=ep.get("poster"),
                    )
                )
            return

        # 2) TMDB season details
        if self.tmdb_id and tmdb_client.api_key:
            data = tmdb_client._make_request(f"tv/{self.tmdb_id}/season/{int(number_season)}", {"language": "it-IT"})
            eps = (data or {}).get("episodes") or []
            if eps:
                for ep in eps:
                    e_num = int(ep.get("episode_number") or 0)
                    if e_num <= 0:
                        continue
                    season.episodes.add(
                        Episode(
                            id=str(ep.get("id") or f"{self.tmdb_id}:{number_season}:{e_num}"),
                            number=e_num,
                            name=ep.get("name") or f"Episode {e_num}",
                            description=ep.get("overview"),
                            duration=int(ep.get("runtime") or 0),
                            poster=tmdb_client._image_url(ep.get("still_path"), "w500") if ep.get("still_path") else None,
                        )
                    )
                return

        # 3) IMDb GraphQL season episodes
        imdb_id = self._resolve_imdb_id_for_series()
        if imdb_id:
            for ep in _imdb_graphql_season_episodes(imdb_id, int(number_season)):
                season.episodes.add(
                    Episode(
                        id=ep["id"],
                        number=ep["number"],
                        name=ep["name"],
                        description=ep.get("description"),
                        duration=ep.get("duration") or 0,
                        poster=ep.get("poster"),
                    )
                )

    def getNumberSeason(self) -> int:
        with self._collect_lock:
            if not self.seasons_manager.seasons:
                self.collect_info_title()
        return len(self.seasons_manager.seasons)

    def getEpisodeSeasons(self, season_number: int) -> list:
        season = self.seasons_manager.get_season_by_number(season_number)
        if not season:
            return []
        with self._collect_lock:
            if not season.episodes.episodes:
                self.collect_info_season(season_number)
        return season.episodes.episodes
