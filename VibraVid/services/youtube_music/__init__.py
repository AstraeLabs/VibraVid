# 14.10.26

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from rich.console import Console

from VibraVid.core.downloader import YTDLPDownloader
from VibraVid.core.music_import import register_import_cli_args, run_csv_import
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services._base import Entries, EntriesManager, site_constants
from VibraVid.services._base.object import Episode, Season, SeasonManager
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager

from .downloader import download_album_tracks, download_song

indice = 14
_useFor = "Song"
_service = {"label": "YouTube Music"}
console = Console()
logger = logging.getLogger(__name__)
entries_manager = EntriesManager()
table_show_manager = TVShowManager()
_ytmusic_client = None


def register_cli_args(parser) -> list[str]:
    """Register YouTube Music CLI options."""
    group = parser.add_argument_group("YouTube Music options")
    return register_import_cli_args(group)


@dataclass
class YTMusicTrack:
    video_id: str
    title: str
    artist: str
    album: str
    duration: int
    thumbnail: str
    url: str


def _get_ytmusic():
    """Lazy init YTMusic client."""
    global _ytmusic_client
    if _ytmusic_client is None:
        try:
            from ytmusicapi import YTMusic
            _ytmusic_client = YTMusic()
        except Exception as e:
            logger.error(f"[youtube_music] Failed to init ytmusicapi: {e}")
            return None
    return _ytmusic_client


def _search_youtube_music(query: str, limit: int = 25) -> list[YTMusicTrack]:
    """Search YouTube Music via ytmusicapi for tracks."""
    yt = _get_ytmusic()
    if not yt:
        # Fallback to yt-dlp
        return _search_youtube_music_ytdlp(query, limit)

    try:
        results = yt.search(query, filter="songs", limit=limit)
    except Exception as e:
        logger.error(f"[youtube_music] ytmusicapi search failed: {e}")
        return _search_youtube_music_ytdlp(query, limit)

    tracks = []
    for r in results:
        if not r.get("videoId"):
            continue
        video_id = r["videoId"]
        artists = r.get("artists", [])
        artist_name = artists[0]["name"] if artists else r.get("album", {}).get("name", "Unknown")
        tracks.append(YTMusicTrack(
            video_id=video_id,
            title=r.get("title", "Unknown"),
            artist=artist_name,
            album=r.get("album", {}).get("name", ""),
            duration=_parse_duration(r.get("duration", "0:00")),
            thumbnail=r.get("thumbnails", [{}])[-1].get("url", "") if r.get("thumbnails") else "",
            url=f"https://music.youtube.com/watch?v={video_id}",
        ))
    return tracks


def _search_youtube_music_ytdlp(query: str, limit: int = 25) -> list[YTMusicTrack]:
    """Fallback search via yt-dlp."""
    result = YTDLPDownloader.extract_info(f"ytsearch{limit}:{query} music")
    if not result:
        logger.error("[youtube_music] yt-dlp search failed")
        return []

    tracks = []
    for entry in (result.get("entries") or [])[:limit]:
        if not entry or not entry.get("id"):
            continue
        tracks.append(YTMusicTrack(
            video_id=entry["id"],
            title=entry.get("title", "Unknown"),
            artist=entry.get("artist", entry.get("uploader", "Unknown")),
            album=entry.get("album", ""),
            duration=entry.get("duration", 0) or 0,
            thumbnail=entry.get("thumbnail", "") or (f"https://i.ytimg.com/vi/{entry['id']}/maxresdefault.jpg" if entry.get("id") else ""),
            url=f"https://music.youtube.com/watch?v={entry['id']}",
        ))
    return tracks


def _search_youtube_music_albums(query: str, limit: int = 10) -> list[dict]:
    """Search YouTube Music albums via ytmusicapi."""
    yt = _get_ytmusic()
    if not yt:
        return _search_youtube_music_albums_ytdlp(query, limit)

    try:
        results = yt.search(query, filter="albums", limit=limit)
    except Exception as e:
        logger.error(f"[youtube_music] ytmusicapi album search failed: {e}")
        return _search_youtube_music_albums_ytdlp(query, limit)

    albums = []
    for r in results:
        browse_id = r.get("browseId")
        if not browse_id:
            continue
        albums.append({
            "id": browse_id,
            "name": r.get("title", "Unknown Album"),
            "artists": r.get("artists", [{}])[0].get("name", "Unknown") if r.get("artists") else "Unknown",
            "release_date": str(r.get("year", "")),
            "cover_url": r.get("thumbnails", [{}])[-1].get("url", "") if r.get("thumbnails") else "",
            "external_url": f"https://music.youtube.com/browse/{browse_id}",
        })
    return albums[:limit]


def _search_youtube_music_albums_ytdlp(query: str, limit: int = 10) -> list[dict]:
    """Fallback album search via yt-dlp."""
    result = YTDLPDownloader.extract_info(f"ytsearch{limit}:{query} album playlist")
    if not result:
        logger.error("[youtube_music] yt-dlp album search failed")
        return []

    albums = []
    seen = set()
    for entry in result.get("entries") or []:
        if not entry or not entry.get("id"):
            continue
        title_lower = entry.get("title", "").lower()
        uploader_lower = entry.get("uploader", "").lower()
        is_album_like = (
            any(kw in title_lower for kw in ["album", "playlist", "full album", "ep", "lp", "mix", "discography", "raccolta", "collection"]) or
            any(kw in uploader_lower for kw in ["topic", "official", "vevo", "records", "music"]) or
            (entry.get("duration", 0) or 0) > 1200
        )
        if is_album_like:
            aid = entry["id"]
            if aid not in seen:
                seen.add(aid)
                albums.append({
                    "id": aid,
                    "name": entry.get("title", "Unknown Album"),
                    "artists": entry.get("artist", entry.get("uploader", "Unknown")),
                    "release_date": "",
                    "cover_url": entry.get("thumbnail", "") or (f"https://i.ytimg.com/vi/{aid}/maxresdefault.jpg" if aid else ""),
                    "external_url": f"https://music.youtube.com/playlist?list={aid}",
                })
    return albums[:limit]


def _parse_duration(duration_str: str) -> int:
    """Parse duration string (e.g., '3:28') to seconds."""
    if not duration_str:
        return 0
    try:
        parts = duration_str.split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except (ValueError, IndexError):
        pass
    return 0


def _search_youtube_music_playlists(query: str, limit: int = 5) -> list[dict]:
    """Search YouTube Music playlists via ytmusicapi."""
    yt = _get_ytmusic()
    if not yt:
        return []
    try:
        results = yt.search(query, filter="playlists", limit=limit)
    except Exception as e:
        logger.debug(f"[youtube_music] ytmusicapi playlist search failed: {e}")
        return []

    playlists = []
    for r in results or []:
        bid = r.get("browseId") or r.get("playlistId")
        if not bid:
            continue
        pid = bid[2:] if str(bid).startswith("VL") else str(bid)
        author = r.get("author") or ""
        if isinstance(author, list) and author:
            author = author[0].get("name", "") if isinstance(author[0], dict) else str(author[0])
        playlists.append({
            "id": pid,
            "name": r.get("title", "Unknown Playlist"),
            "author": str(author or ""),
            "cover_url": r.get("thumbnails", [{}])[-1].get("url", "") if r.get("thumbnails") else "",
            "external_url": f"https://music.youtube.com/playlist?list={pid}",
        })
    return playlists[:limit]


def title_search(query: str) -> int:
    """Search YouTube Music for tracks, albums, and playlists."""
    entries_manager.clear()
    table_show_manager.clear()

    tracks = _search_youtube_music(query, limit=20)
    albums = _search_youtube_music_albums(query, limit=6)
    playlists = _search_youtube_music_playlists(query, limit=4)

    logger.info(f"[youtube_music] query={query!r} -> {len(tracks)} track(s), {len(albums)} album(s), {len(playlists)} playlist(s)")

    for t in tracks:
        entry = Entries(
            id=t.video_id,
            name=f"{t.artist} - {t.title}" if t.artist else t.title,
            type="song",
            year="",
            image=t.thumbnail,
            url=t.url,
        )
        entry.title = t.title
        entry.artist = t.artist
        entry.album = t.album
        entry.duration = f"{t.duration // 60}:{t.duration % 60:02d}" if t.duration else "—"
        entry.duration_seconds = t.duration
        entries_manager.add(entry)

    for a in albums:
        entry = Entries(
            id=a["id"],
            name=f"{a['artists']} - {a['name']}" if a['artists'] else a["name"],
            type="album",
            year=a["release_date"],
            image=a["cover_url"],
            url=a["external_url"],
        )
        entry.artist = a["artists"]
        entry.album = a["name"]
        entry.duration = "—"
        entries_manager.add(entry)

    for p in playlists:
        entry = Entries(
            id=p["id"],
            name=f"{p['name']} ({p['author']})" if p["author"] else p["name"],
            type="playlist",
            year="",
            image=p["cover_url"],
            url=p["external_url"],
        )
        entry.artist = p["author"]
        entry.album = p["name"]
        entry.duration = "—"
        entries_manager.add(entry)

    return len(entries_manager)


class AlbumScraper:
    """An album or playlist as the season of a series, for the shared managers."""

    def __init__(self, title, artist, cover_url, year, seasons_manager, is_playlist: bool = False):
        self.title = title
        self.artist = artist
        self.cover_url = cover_url
        self.year = year
        self.seasons_manager = seasons_manager
        self.is_playlist = is_playlist

    def getEpisodeSeasons(self, season_number: int):
        """Return the tracklist as episode dicts for the shared managers."""
        season = self.seasons_manager.get_season_by_number(season_number)
        if not season:
            return []
        ep_list = season.episodes.episodes
        total = len(ep_list)
        episodes = []
        for ep in ep_list:
            episodes.append({
                "id": ep.id,
                "name": ep.name,
                "number": ep.number,
                "total_tracks": total,
                "url": ep.url,
                "duration_seconds": ep.duration_seconds,
                "artist": ep.artist,
                "album": getattr(ep, "album", "") or self.title,
                "year": self.year,
                "cover": ep.cover,
            })
        return episodes


def _build_album_scraper(select_title: Entries):
    """Build album tracklist from YouTube Music album (ytmusicapi)."""
    yt = _get_ytmusic()
    if not yt:
        return _build_album_scraper_ytdlp(select_title)

    album_id = str(getattr(select_title, "id", "") or "").strip()
    if not album_id:
        console.print(f"[red]Cannot resolve YouTube Music album id for '{select_title.name}'")
        return None

    try:
        album = yt.get_album(album_id)
    except Exception as e:
        console.print(f"[red]Failed to fetch album '{select_title.name}': {e}")
        logger.error(f"ytmusicapi get_album error: {e}")
        return None

    tracks = album.get("tracks", [])
    if not tracks:
        return None

    scraper_title = album.get("title", "Unknown Album")
    scraper_artist = album.get("artists", [{}])[0].get("name", "") if album.get("artists") else (tracks[0].get("artists", [{}])[0].get("name", "") if tracks and tracks[0].get("artists") else "")
    scraper_cover = album.get("thumbnails", [{}])[-1].get("url", "") if album.get("thumbnails") else ""
    scraper_year = str(album.get("year", ""))

    seasons_manager = SeasonManager()
    season = Season(id=1, number=1, name=scraper_title)
    
    for i, track in enumerate(tracks, start=1):
        episode = {
            "id": track.get("videoId"),
            "name": track.get("title", "Unknown Track"),
            "number": i,
            "url": f"https://music.youtube.com/watch?v={track.get('videoId')}",
            "duration_seconds": _parse_duration(track.get("duration", "0:00")),
            "artist": track.get("artists", [{}])[0].get("name", "") if track.get("artists") else scraper_artist,
            "album": scraper_title,
            "year": scraper_year,
            "cover": scraper_cover,
        }
        season.episodes.add(Episode(**episode))
    
    seasons_manager.add(season)

    return AlbumScraper(scraper_title, scraper_artist, scraper_cover, scraper_year, seasons_manager)


def _build_album_scraper_ytdlp(select_title: Entries):
    """Fallback: build album from YouTube playlist via yt-dlp."""
    playlist_id = str(getattr(select_title, "id", "") or "").strip()
    if not playlist_id:
        console.print(f"[red]Cannot resolve YouTube playlist id for '{select_title.name}'")
        return None

    result = YTDLPDownloader.extract_info(f"https://music.youtube.com/playlist?list={playlist_id}")
    if not result:
        console.print(f"[red]Failed to fetch album '{select_title.name}'")
        logger.error(f"YTMusic album fetch error for playlist {playlist_id}")
        return None

    entries = result.get("entries") or []
    if not entries:
        return None

    scraper_title = result.get("title", "Unknown Album")
    scraper_artist = result.get("uploader", "") or (entries[0].get("artist", "") if entries else "")
    scraper_cover = result.get("thumbnail", "") or (entries[0].get("thumbnail", "") if entries else "")

    seasons_manager = SeasonManager()
    season = Season(id=1, number=1, name=scraper_title)
    
    for i, entry in enumerate(entries, start=1):
        episode = {
            "id": entry.get("id"),
            "name": entry.get("title", "Unknown Track"),
            "number": i,
            "url": f"https://music.youtube.com/watch?v={entry.get('id')}",
            "duration_seconds": entry.get("duration", 0) or 0,
            "artist": entry.get("artist", entry.get("uploader", scraper_artist)),
            "album": scraper_title,
            "year": "",
            "cover": scraper_cover,
        }
        season.episodes.add(Episode(**episode))
    
    seasons_manager.add(season)

    return AlbumScraper(scraper_title, scraper_artist, scraper_cover, "", seasons_manager)


def _build_playlist_scraper(select_title: Entries):
    """Build playlist tracklist from YouTube Music playlist (ytmusicapi, fallback yt-dlp)."""
    playlist_id = str(getattr(select_title, "id", "") or "").strip()
    if not playlist_id:
        console.print(f"[red]Cannot resolve YouTube Music playlist id for '{select_title.name}'")
        return None

    yt = _get_ytmusic()
    if yt:
        try:
            pl = yt.get_playlist(playlist_id, limit=200)
            tracks = pl.get("tracks") or []
            if tracks:
                scraper_title = pl.get("title") or getattr(select_title, "album", "") or "Unknown Playlist"
                author = pl.get("author") or {}
                scraper_artist = author.get("name", "") if isinstance(author, dict) else str(author or "")
                scraper_cover = pl.get("thumbnails", [{}])[-1].get("url", "") if pl.get("thumbnails") else ""

                seasons_manager = SeasonManager()
                season = Season(id=1, number=1, name=scraper_title)
                for i, track in enumerate(tracks, start=1):
                    vid = track.get("videoId")
                    if not vid:
                        continue
                    t_album = track.get("album") or {}
                    t_artists = track.get("artists") or []
                    t_thumbs = track.get("thumbnails") or []
                    episode = {
                        "id": vid,
                        "name": track.get("title", "Unknown Track"),
                        "number": i,
                        "url": f"https://music.youtube.com/watch?v={vid}",
                        "duration_seconds": _parse_duration(track.get("duration", "0:00")),
                        "artist": t_artists[0].get("name", "") if t_artists and isinstance(t_artists[0], dict) else scraper_artist,
                        "album": t_album.get("name", "") if isinstance(t_album, dict) else scraper_title,
                        "year": "",
                        "cover": (t_thumbs[-1].get("url", "") if t_thumbs else "") or scraper_cover,
                    }
                    season.episodes.add(Episode(**episode))
                seasons_manager.add(season)
                return AlbumScraper(scraper_title, scraper_artist, scraper_cover, "", seasons_manager, is_playlist=True)
        except Exception as e:
            logger.warning(f"[youtube_music] ytmusicapi get_playlist failed ({e}), falling back to yt-dlp")

    scraper = _build_album_scraper_ytdlp(select_title)
    if scraper is not None:
        scraper.is_playlist = True
    return scraper


def download_album(select_title: Entries, season_selection=None, episode_selection=None, scrape_serie=None):
    """Drive the shared season/episode pipeline for a YouTube Music album or playlist."""
    start_name = select_title.name if select_title else "Unknown"
    kind = str(getattr(select_title, "type", "album")).lower()
    console.print(f"\n[yellow]Download {kind}: [red]{site_constants.SITE_NAME} -> [cyan]{start_name}\n")

    if scrape_serie is None:
        scrape_serie = _build_playlist_scraper(select_title) if kind == "playlist" else _build_album_scraper(select_title)
        if scrape_serie is None:
            return (None, False, f"Could not load {kind} metadata")

    seasons_count = len(scrape_serie.seasons_manager)

    def _download_episode_callback(season_number: int, download_all: bool, episode_selection=None):
        from VibraVid.services._base.tv_download_manager import process_episode_download
        process_episode_download(
            index_season_selected=season_number,
            scrape_serie=scrape_serie,
            download_video_callback=lambda ep, sn, ei: download_album_tracks(
                ep,
                sn,
                ei,
                scrape_serie,
            ),
            download_all=download_all,
            episode_selection=episode_selection,
        )

    from VibraVid.services._base.tv_download_manager import process_season_selection
    process_season_selection(
        scrape_serie=scrape_serie,
        seasons_count=seasons_count,
        season_selection=season_selection,
        episode_selection=episode_selection,
        download_episode_callback=_download_episode_callback,
    )

    entries_manager.clear()
    table_show_manager.clear()


def process_search_result(select_title, selections=None, scrape_serie=None):
    """Route songs to download_song, albums and playlists to the series pipeline."""
    if select_title is None:
        console.print("[yellow]No title selected.")
        return False

    media_type = str(getattr(select_title, "type", "")).lower()

    if media_type in ("album", "playlist"):
        if scrape_serie is None:
            scrape_serie = _build_playlist_scraper(select_title) if media_type == "playlist" else _build_album_scraper(select_title)
            if scrape_serie is None:
                return False

        from VibraVid.services._base.site_search_manager import base_process_search_result
        return base_process_search_result(
            select_title=select_title,
            download_series_func=download_album,
            media_search_manager=entries_manager,
            table_show_manager=table_show_manager,
            selections=selections,
            scrape_serie=scrape_serie,
        )

    from VibraVid.services._base.site_search_manager import base_process_search_result
    return base_process_search_result(
        select_title=select_title,
        download_film_func=download_song,
        media_search_manager=entries_manager,
        table_show_manager=table_show_manager,
        selections=selections,
        scrape_serie=scrape_serie,
    )


_search, _ = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    process_result=process_search_result,
)


def process_csv(csv_path: str, dry_run: bool = False, limit: int = 0, log_path: str | None = None) -> dict:
    """Batch-import and download Spotify/Exportify CSV, JSON, or TXT tracks via YouTube Music."""
    def _search_fn(query: str) -> list[dict]:
        tracks = _search_youtube_music(query, limit=15)
        return [
            {
                "id": t.video_id,
                "title": t.title,
                "artist": t.artist,
                "album": t.album,
                "duration": int(t.duration or 0),
                "raw": t,
            }
            for t in tracks
        ]

    def _download_fn(match: dict) -> str | None:
        t: YTMusicTrack = match["raw"]
        entry = Entries(
            id=t.video_id,
            name=f"{t.artist} - {t.title}" if t.artist else t.title,
            type="song",
            year="",
            image=t.thumbnail,
            url=t.url,
        )
        entry.title = t.title
        entry.artist = t.artist
        entry.album = t.album
        entry.duration_seconds = t.duration
        return download_song(entry)

    return run_csv_import(
        csv_path,
        service_name="youtube_music",
        search_fn=_search_fn,
        download_fn=_download_fn,
        dry_run=dry_run,
        limit=limit,
        log_path=log_path,
    )


def search(
    string_to_search: str | None = None,
    get_onlyDatabase: bool = False,
    direct_item: dict | None = None,
    selections: dict | None = None,
    scrape_serie=None,
):
    """Support `--csv` batch import, otherwise delegate to the standard YouTube Music search entrypoint."""
    if direct_item is None and not get_onlyDatabase:
        opts = getattr(context_tracker, "site_options", None) or {}
        csv_path = opts.get("csv")
        if csv_path:
            process_csv(
                str(csv_path),
                dry_run=bool(opts.get("dry_run")),
                limit=int(opts.get("limit") or 0),
                log_path=opts.get("import_log"),
            )
            return True

    return _search(string_to_search, get_onlyDatabase, direct_item, selections, scrape_serie)