import logging
import re

from rich.console import Console

from VibraVid.services._base import Entries, EntriesManager, site_constants
from VibraVid.services._base.object import Episode, Season, SeasonManager
from VibraVid.services._base.site_search_manager import base_process_search_result, make_search_entrypoints
from VibraVid.services._base.tv_download_manager import process_season_selection
from VibraVid.utils import TVShowManager

from .client import client
from .downloader import download_album_tracks, download_song
from .spotiflac import shared_progress_session

indice = 17
_useFor = "Song"
console = Console()
logger = logging.getLogger(__name__)
entries_manager = EntriesManager()
table_show_manager = TVShowManager()

# Zero-width/format characters Spotify sprinkles in some titles (e.g. U+2060 in single names)
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u2060-\u2069\ufeff]")
_SPOTIFY_ID_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(track|album|playlist)|spotify:(track|album|playlist))[:/]([A-Za-z0-9]{22})"
)


def _clean_name(value: str) -> str:
    """Strip invisible format characters and collapse whitespace."""
    return " ".join(_INVISIBLE_RE.sub("", str(value or "")).split())


def _track_payload(spotify_id, canonical, title, artist, image="", year="", album="", duration=None, track=None) -> dict:
    return {
        "id": spotify_id, "name": f"{artist} - {title}" if artist else title, "type": "song",
        "url": canonical, "image": image, "year": year, "title": title, "artist": artist,
        "album": album, "duration_seconds": duration, "track": track,
    }


def _oembed(url: str) -> dict:
    """Title and artwork for a Spotify URL, without needing the GraphQL token."""
    from VibraVid.utils.http_client import create_client

    try:
        with create_client() as http:
            response = http.get("https://open.spotify.com/oembed", params={"url": url}, timeout=20)
        return response.json() if response.status_code == 200 else {}
    except Exception:
        return {}


def resolve_url(url: str):
    """Turn a Spotify track/album URL into an Entries dict for a direct download."""
    match = _SPOTIFY_ID_RE.search(str(url or ""))
    if not match:
        return None

    kind = match.group(1) or match.group(2)
    spotify_id = match.group(3)
    canonical = f"https://open.spotify.com/{kind}/{spotify_id}"
    meta = _oembed(canonical)
    name = _clean_name(meta.get("title") or spotify_id)
    image = meta.get("thumbnail_url") or ""

    if kind == "album":
        # oembed occasionally answers 5xx for albums: fall back to the GraphQL tracklist metadata.
        if not name or name == spotify_id:
            tracks = client.get_album_tracks(spotify_id) or []
            if tracks:
                name = _clean_name((tracks[0].get("album") or {}).get("name") or name)
                image = image or tracks[0].get("image") or ""
        return {"id": spotify_id, "name": name, "type": "album", "url": canonical, "image": image}

    if kind == "playlist":
        return {"id": spotify_id, "name": name, "type": "playlist", "url": canonical, "image": image}

    # Track: official metadata straight from the track id, no text search needed.
    info = client.get_track(spotify_id)
    if info:
        title = _clean_name(info.get("title") or name)
        artist = _clean_name(", ".join(info.get("artists") or []))
        return _track_payload(
            spotify_id, canonical, title, artist, info.get("image") or image,
            info.get("year") or "", _clean_name(info.get("album") or ""),
            info.get("duration_seconds"), info.get("track_number"),
        )

    # Fallback: match the id in a title search when the GraphQL call fails.
    for result in client.search_songs(name, limit=10) or []:
        if str(result.get("id")) != spotify_id:
            continue
        title = _clean_name(result.get("title") or name)
        artist = _clean_name((result.get("artist") or {}).get("name", ""))
        return _track_payload(
            spotify_id, canonical, title, artist, result.get("image") or image,
            str(result.get("year") or ""), _clean_name((result.get("album") or {}).get("name", "")),
            result.get("duration"),
        )

    return {"id": spotify_id, "name": name, "type": "song", "url": canonical, "image": image, "title": name}


def _name_key(value: str) -> str:
    return _clean_name(value).lower()


class _AlbumScraper:
    def __init__(self, title, artist, cover_url, year, seasons_manager):
        self.title = title
        self.artist = artist
        self.cover_url = cover_url
        self.year = year
        self.seasons_manager = seasons_manager

    def getNumberSeason(self):
        return None

    def getEpisodeSeasons(self, season_number: int):
        """Return the tracklist as episode dicts for the shared managers."""
        season = self.seasons_manager.get_season_by_number(season_number)
        if not season:
            return []
        return [
            {
                "id": ep.id, "name": ep.name, "number": ep.number, "url": ep.url,
                "duration": ep.duration_seconds, "duration_seconds": ep.duration_seconds,
                "artist": ep.artist, "album": self.title, "year": self.year, "cover": ep.cover,
            }
            for ep in season.episodes.episodes
        ]


def _build_album_scraper(select_title: Entries):
    """Build album tracklist from Spotiflac client."""
    album_id = str(getattr(select_title, "id", "") or "").strip()
    if not album_id:
        console.print(f"[red]Cannot resolve Spotify album id for '{select_title.name}'")
        return None

    is_playlist = bool(getattr(select_title, "is_playlist", False)) or str(getattr(select_title, "type", "")).lower() == "playlist"
    try:
        tracks = client.get_playlist_tracks(album_id) if is_playlist else client.get_album_tracks(album_id)
    except Exception as e:
        console.print(f"[red]Failed to fetch album '{select_title.name}': {e}")
        logger.error(f"[spotiflac] tracklist error: {e}")
        return None

    if not tracks:
        console.print(f"[red]No tracks found for album '{select_title.name}'")
        return None

    scraper_title = getattr(select_title, "album", "") or getattr(select_title, "name", "Unknown Album")
    scraper_artist = getattr(select_title, "artist", "")
    scraper_cover = getattr(select_title, "image", "") or getattr(select_title, "poster", "")
    scraper_year = getattr(select_title, "year", "")

    seasons_manager = SeasonManager()
    season = Season(id=1, number=1, name=scraper_title)

    for i, track in enumerate(tracks, start=1):
        artist_name = (track.get("artist") or {}).get("name", "") or scraper_artist
        track_id = track.get("id", "")
        season.episodes.add(Episode(
            id=track_id, name=track.get("title", "Unknown Track"), number=i,
            url=track.get("url", f"https://open.spotify.com/track/{track_id}"),
            duration=track.get("duration", 0), duration_seconds=track.get("duration", 0),
            artist=artist_name, album=scraper_title, year=scraper_year,
            cover=track.get("image", "") or scraper_cover,
        ))

    seasons_manager.add(season)
    return _AlbumScraper(scraper_title, scraper_artist, scraper_cover, scraper_year, seasons_manager)


def download_album(select_title: Entries, season_selection=None, episode_selection=None, scrape_serie=None):
    """Drive the shared season/episode pipeline for a Spotiflac album."""
    start_name = select_title.name if select_title else "Unknown"
    console.print(f"\n[yellow]Download album: [red]{site_constants.SITE_NAME} -> [cyan]{start_name}\n")

    if scrape_serie is None:
        scrape_serie = _build_album_scraper(select_title)
        if scrape_serie is None:
            return (None, False, "Could not load album metadata")

    seasons_count = len(scrape_serie.seasons_manager)

    def _download_episode_callback(season_number: int, download_all: bool, episode_selection=None):
        from VibraVid.services._base.tv_download_manager import process_episode_download

        process_episode_download(
            index_season_selected=season_number,
            scrape_serie=scrape_serie,
            download_video_callback=lambda ep, _sn, _ei: download_album_tracks(ep, scrape_serie),
            download_all=download_all,
            episode_selection=episode_selection,
        )

    process_season_selection(
        scrape_serie=scrape_serie,
        seasons_count=seasons_count,
        season_selection=season_selection,
        episode_selection=episode_selection,
        download_episode_callback=_download_episode_callback,
    )

    entries_manager.clear()
    table_show_manager.clear()


def title_search(query: str) -> int:
    """Search Spotify catalog for songs and albums via Spotiflac client."""
    entries_manager.clear()
    table_show_manager.clear()

    try:
        # One GraphQL search returns tracks, albums, artists and playlists at once.
        data = client.search_async(query, limit=25)
        songs = data.get("tracks") or [] if isinstance(data, dict) else []
        albums = data.get("albums") or [] if isinstance(data, dict) else []
    except Exception as e:
        logger.exception(f"[spotiflac] Spotify search failed for {query!r}")
        console.print(f"[red]Search failed: {e}")
        return 0

    logger.info(f"[spotiflac] query={query!r} -> {len(songs)} song(s), {len(albums)} album(s)")

    seen_ids: set[str] = set()
    song_keys: set[tuple[str, str]] = set()
    album_keys: set[tuple[str, str]] = set()

    for r in songs or []:
        song_id = str(r.get("id") or "")
        url = r.get("url", "")
        if not song_id or not url or song_id in seen_ids:
            continue
        seen_ids.add(song_id)
        artist = _clean_name((r.get("artist") or {}).get("name", ""))
        title = _clean_name(r.get("title", ""))
        song_key = (_name_key(artist), _name_key(title))
        if song_key in song_keys:
            continue
        entries_manager.add(Entries(
            id=r.get("id"), name=f"{artist} - {title}" if artist else title, type="song",
            year=str(r.get("year", "") or ""), image=r.get("image", ""), url=url,
            title=title, artist=artist, album=_clean_name((r.get("album") or {}).get("name", "")),
            duration_seconds=r.get("duration"),
        ))
        song_keys.add(song_key)

    for r in albums or []:
        album_id = str(r.get("id") or "")
        url = r.get("url", "")
        if not album_id or not url or album_id in seen_ids:
            continue
        seen_ids.add(album_id)
        artist = _clean_name((r.get("artist") or {}).get("name", ""))
        name = _clean_name(r.get("name", ""))
        album_key = (_name_key(artist), _name_key(name))
        if album_key in album_keys:
            continue
        if album_key in song_keys and int(r.get("total_tracks") or 0) <= 1:
            continue
        album_keys.add(album_key)
        entries_manager.add(Entries(
            id=r.get("id"), name=f"{artist} - {name}" if artist else name, type="album",
            year=str(r.get("year", "") or ""), image=r.get("image", ""), url=url,
            artist=artist, album=name,
        ))

    return len(entries_manager)


def process_search_result(select_title, selections=None, scrape_serie=None):
    """Route selected media to the spotiflac download path."""
    if select_title is None:
        console.print("[yellow]No title selected.")
        return False

    media_type = str(getattr(select_title, "type", "")).lower()

    if media_type == "playlist":
        # base_process_search_result only routes album/tv/film
        select_title.is_playlist = True
        select_title.type = "album"
        media_type = "album"

    if media_type == "album":
        if scrape_serie is None:
            scrape_serie = _build_album_scraper(select_title)
            if scrape_serie is None:
                return False

        return base_process_search_result(
            select_title=select_title,
            download_series_func=download_album,
            media_search_manager=entries_manager,
            table_show_manager=table_show_manager,
            selections=selections,
            scrape_serie=scrape_serie,
        )

    return base_process_search_result(
        select_title=select_title,
        download_film_func=download_song,
        media_search_manager=entries_manager,
        table_show_manager=table_show_manager,
        selections=selections,
        scrape_serie=scrape_serie,
    )


def register_cli_args(parser) -> list:
    """Register CLI options."""
    group = parser.add_argument_group("Spotify options")
    group.add_argument("--url", dest="url", default=None, metavar="URL", help="Spotify track, album or playlist URL.")
    return ["url"]


_custom_process_search_result = process_search_result

_raw_search, _raw_process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_song,
    download_series=download_album,
    resolve_url=resolve_url,
    process_result=_custom_process_search_result,
)


def search(*args, **kwargs):
    """Search Spotify, keeping one shared CLI progress bar across the whole download batch."""
    with shared_progress_session():
        return _raw_search(*args, **kwargs)


def process_search_result(*args, **kwargs):
    """Download a selected Spotify track/album through the shared CLI progress bar."""
    with shared_progress_session():
        return _raw_process_search_result(*args, **kwargs)
