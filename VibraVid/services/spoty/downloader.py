# 13.11.26

import logging
import os
import re
import shutil

from rich.console import Console

from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services._base import Entries, print_download_header, site_constants
from VibraVid.utils import start_message
from VibraVid.setup import get_ffmpeg_path, get_ffprobe_path
from VibraVid.setup.binary_paths import binary_paths

from .spotiflac import SpotiflacDownloader, _SharedBarProxy, _unique_dest_path, get_shared_bar, spotify_print

# --- ffprobe/ffmpeg for SpotiFLAC ----------------------------------------
for _getter in (get_ffprobe_path, get_ffmpeg_path):
    _tool = _getter()
    if _tool and os.path.exists(_tool):
        _tool_dir = os.path.dirname(_tool)
        if _tool_dir not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = _tool_dir + os.pathsep + os.environ.get("PATH", "")

# --- Silence noisy loggers (hpack/httpx/pydoll) ---------------
# The general log level remains from config.toml; here only DEBUG logs from
# third-party libraries that would clutter the terminal are suppressed.
for _noisy in ("hpack", "httpx", "httpcore", "urllib3", "pydoll", "SpotiFLAC"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

console = Console()
logger = logging.getLogger(__name__)


def _yt_dlp_runtime_args() -> dict:
    """Return yt-dlp runtime options for the optional YouTube fallback."""
    from VibraVid.setup.checker import check_deno

    args: dict = {}
    deno = check_deno(download=False)
    if deno:
        args["deno_path"] = deno
    else:
        node_name = "node.exe" if binary_paths.system == "windows" else "node"
        bundled_node = binary_paths.get_binary_path("node", node_name)
        node = bundled_node or shutil.which("node")
        if node:
            args["no_js_runtimes"] = True
            args["js_runtimes"] = f"node:{node}"
        else:
            logger.warning("[spotiflac] no yt-dlp JS runtime (deno/node) found: YouTube fallback may lack some formats")

    for _getter in (get_ffmpeg_path, get_ffprobe_path):
        _tool = _getter()
        if _tool and os.path.exists(_tool):
            args["ffmpeg_location"] = os.path.dirname(_tool)
            break
    return args


def _field(source, key: str, default=""):
    return source.get(key, default) if isinstance(source, dict) else getattr(source, key, default)


def _entry_cover(select_title) -> str:
    """Cover URL from service Entries (``image``) or GUI Entries (``poster``/``raw_data``)."""
    cover = getattr(select_title, "image", "") or getattr(select_title, "poster", "") or ""
    if not cover:
        raw = getattr(select_title, "raw_data", None)
        if isinstance(raw, dict):
            cover = raw.get("image") or raw.get("cover") or raw.get("poster") or ""
    return cover or ""


def _youtube_search_queries(artist: str, title: str) -> list[str]:
    """Build YouTube search queries, starting from the primary artist only.

    Spotify lists every credited artist (``"Sayf, Jiz, Laboo"``); feeding the
    whole comma-separated string to YouTube search often returns zero results.
    Trying the first artist first is much more reliable and falls back to the
    full credit/title-only queries only when needed.
    """
    queries: list[str] = []

    def _add(query: str) -> None:
        cleaned = " ".join(str(query or "").split())
        if cleaned and cleaned not in queries:
            queries.append(cleaned)

    first_artist = ""
    if artist:
        first_artist = re.split(
            r"\s*(?:,|&|/|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*",
            artist,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip()
    if first_artist:
        _add(f"{first_artist} - {title}")
    if artist and artist.strip() != first_artist:
        _add(f"{artist} - {title}")
        _add(f"{artist.replace(',', ' ')} {title}")
    if not first_artist:
        _add(f"{title} audio")
    return queries[:3]


def _download_via_youtube(select_title, title: str) -> str | None:
    """Fallback: download the track from YouTube (yt-dlp) when lossless is unavailable."""
    import tempfile

    from VibraVid.core.downloader import YTDLPDownloader
    from VibraVid.core.muxing.helper.audio import process_song
    from VibraVid.provider.musiclyric import get_lyrics
    from VibraVid.services._base.tv_display_manager import map_song_path

    artist = getattr(select_title, "artist", "")
    album = getattr(select_title, "album", "")
    year = getattr(select_title, "year", "")
    cover = _entry_cover(select_title)
    track_number = getattr(select_title, "track", None)
    duration = getattr(select_title, "duration_seconds", None)
    album_artist = getattr(select_title, "album_artist", "")

    queries = _youtube_search_queries(artist, title) or [title or artist]
    spotify_print("[yellow]Lossless not available, Yt Music fallback[/yellow]")

    # Prefer Opus (the original fallback behaviour); fall back to M4A when the
    # WebM/Opus formats are unavailable or YouTube answers HTTP 403.
    attempts = (
        ("bestaudio[ext=webm]", "opus", "OPUS"),
        ("bestaudio[ext=m4a]", "m4a", "M4A"),
    )
    runtime_args = _yt_dlp_runtime_args()

    with tempfile.TemporaryDirectory() as temp_dir:
        # Native yt-dlp progress: its own row with size/speed like the other downloaders.
        _saved_site = context_tracker.site_name
        _saved_poster = context_tracker.poster_url
        context_tracker.site_name = "youtube"
        context_tracker.poster_url = cover or _saved_poster
        downloaded = None
        yt_error = None
        chosen_label = "M4A"
        attempt_index = 0
        shared_bar = get_shared_bar()
        ytdlp_bar_mod = None
        ytdlp_orig_bar_cls = None
        if shared_bar is not None:
            from VibraVid.core.downloader import yt_dlp_downloader as ytdlp_bar_mod

            ytdlp_orig_bar_cls = ytdlp_bar_mod.DownloadBarManager
            ytdlp_bar_mod.DownloadBarManager = lambda download_id=None: _SharedBarProxy(shared_bar, download_id)
        try:
            for query in queries:
                for format_spec, audio_format, label in attempts:
                    attempt_index += 1
                    try:
                        downloaded, stopped, yt_error = YTDLPDownloader(
                            url=f"ytsearch1:{query}",
                            output_dir=temp_dir,
                            filename=f"track_{attempt_index}",
                            format_spec=format_spec,
                            extract_audio=True,
                            audio_format=audio_format,
                            audio_quality="0",
                            no_playlist=True,
                            **runtime_args,
                        ).start()
                    except Exception:
                        logger.exception("[spotiflac] YouTube fallback crashed")
                        return None
                    if downloaded:
                        chosen_label = label
                        break
                    if stopped:
                        return None
                    logger.debug(f"[spotiflac] YouTube fallback {label} attempt failed: {yt_error}")
                    if yt_error and "output file not found" in yt_error:
                        break
                if downloaded:
                    break
        finally:
            if ytdlp_bar_mod is not None and ytdlp_orig_bar_cls is not None:
                ytdlp_bar_mod.DownloadBarManager = ytdlp_orig_bar_cls
            context_tracker.site_name = _saved_site
            context_tracker.poster_url = _saved_poster
        if yt_error or not downloaded:
            return None

        downloaded_file = str(downloaded)
        path_components, filename = map_song_path(
            artist=artist, album=album, title=title, year=year, track_number=track_number
        )
        dest_base = os.path.join(site_constants.MUSIC_FOLDER, *path_components, filename)
        os.makedirs(os.path.dirname(dest_base), exist_ok=True)
        final_ext = os.path.splitext(downloaded_file)[1] or ".m4a"
        dest_path = f"{dest_base}{final_ext}"
        dest_path = _unique_dest_path(dest_path)

        shutil.move(downloaded_file, dest_path)
        logger.info(f"[spotiflac] YouTube fallback moved to: {dest_path}")
        context_tracker.report_download_success()
        size_mb = os.path.getsize(dest_path) / (1024 * 1024)
        spotify_print(f"[green]YT Music · {chosen_label} · {size_mb:.1f} MB[/green]")

        lyrics_result = None
        try:
            lyrics_result = get_lyrics(title=title, artist=artist, album=album, duration_seconds=duration)
        except Exception:
            logger.exception("[spotiflac] lyrics lookup crash (YouTube fallback)")

        final_path = process_song(
            file_path=dest_path,
            title=title,
            artist=artist,
            album=album,
            year=year,
            track_number=track_number,
            cover_url=cover,
            album_artist=album_artist,
            lyrics=(lyrics_result or {}).get("lyrics"),
        )
        return final_path


def download_song(select_title) -> str | None:
    """Download a single track resolved via Spotiflac, routed through SpotiflacDownloader."""
    start_message()
    print_download_header(select_title)
    title = getattr(select_title, "title", "") or getattr(select_title, "name", "")
    url = getattr(select_title, "url", "") or ""
    if not url:
        track_id = getattr(select_title, "id", "")
        if track_id:
            url = f"https://open.spotify.com/track/{track_id}"

    dl = SpotiflacDownloader(
        url=url,
        output_dir=site_constants.MUSIC_FOLDER,
        filename=None,
        artist=getattr(select_title, "artist", ""),
        title=title,
        album=getattr(select_title, "album", ""),
        year=getattr(select_title, "year", ""),
        cover=_entry_cover(select_title),
        track_number=getattr(select_title, "track", None),
        duration_seconds=getattr(select_title, "duration_seconds", None),
        album_artist=getattr(select_title, "album_artist", ""),
        site_name="spoty",
        defer_failure=True,
    )
    path, _stopped, error = dl.start()
    if path:
        return str(path)

    fallback_path = None
    try:
        fallback_path = _download_via_youtube(select_title, title)
    except Exception:
        logger.exception(f"[spotiflac] YouTube fallback failed for {title!r}")
    if fallback_path:
        dl._complete(success=True, path=fallback_path)
        return fallback_path

    message = error or f"No source found to download '{title}'."
    dl._complete(success=False, error=message)
    context_tracker.report_download_error(message)
    spotify_print(f"[red]{message}")
    return None


def download_album_tracks(episode_dict, scrape_serie) -> tuple:
    """Download one track of a Spotiflac album."""
    name = _field(episode_dict, "name", None) or "Unknown Track"
    entry = Entries(
        id=_field(episode_dict, "id", None),
        name=name,
        type="song",
        url=_field(episode_dict, "url", None),
        title=name,
        artist=_field(episode_dict, "artist", "") or getattr(scrape_serie, "artist", ""),
        album_artist=getattr(scrape_serie, "artist", ""),
        album=getattr(scrape_serie, "title", ""),
        year=_field(episode_dict, "year", "") or getattr(scrape_serie, "year", ""),
        image=_field(episode_dict, "cover", "") or getattr(scrape_serie, "cover_url", ""),
        duration_seconds=_field(episode_dict, "duration", None),
    )

    path = download_song(entry)
    if path:
        return (path, False, None)
    return (None, False, f"Download failed for '{name}'")
