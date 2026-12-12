# 11.12.26

from __future__ import annotations

import logging
import os

from rich.console import Console

from VibraVid.core.downloader import HLS_Downloader, MP4_Downloader
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services._base import Entries, movie_folder, print_download_header, print_episode_header, series_folder
from VibraVid.services._base.tv_display_manager import map_episode_path, map_movie_path
from VibraVid.services._base.tv_download_manager import process_episode_download, process_season_selection
from VibraVid.utils import config_manager, start_message

from .client import VidFastStream, get_client
from .scrapper import GetSerieInfo

logger = logging.getLogger(__name__)
console = Console()
extension_output = config_manager.config.get("PROCESS", "extension")


def _preferred_server() -> str | None:
    try:
        opts = getattr(context_tracker, "site_options", {}) or {}
        val = opts.get("vidfast_server") or opts.get("server")
        return str(val).strip() if val else None
    except Exception:
        return None


def _media_id_of(entry: Entries) -> str:
    tmdb_id = getattr(entry, "tmdb_id", None)
    if tmdb_id:
        return str(tmdb_id)
    raw_id = getattr(entry, "id", None)
    if raw_id:
        return str(raw_id)
    url = str(getattr(entry, "url", "") or "").rstrip("/")
    return url.rsplit("/", 1)[-1] if "/" in url else ""


def _download_stream(
    stream: VidFastStream,
    output_dir: str,
    filename_base: str,
    refresh_fn,
):
    desc = f" ({stream.server_description})" if stream.server_description else ""
    console.print(f"[cyan][+][/cyan] VidFast server: [yellow]{stream.server_name}[/yellow]{desc}")

    if stream.is_mp4:
        return MP4_Downloader(
            url=stream.url,
            path=os.path.join(output_dir, f"{filename_base}.mp4"),
            referer=stream.headers.get("Referer"),
            headers=stream.headers,
        )

    return HLS_Downloader(
        m3u8_url=stream.url,
        headers=stream.headers,
        manifest_refresh_fn=refresh_fn,
        other_tracks=stream.subtitles or None,
        output_path=os.path.join(output_dir, f"{filename_base}.{extension_output}"),
    ).start()


def download_film(select_title: Entries):
    """Download a movie from VidFast."""
    start_message()
    print_download_header(select_title)

    media_id = _media_id_of(select_title)
    if not media_id:
        logger.error(f"[VidFast] Missing media ID for '{select_title.name}'")
        return None

    client = get_client()
    preferred = _preferred_server()
    stream = client.get_stream("movie", media_id, preferred_server=preferred)
    if not stream:
        console.print(f"[red][!][/red] VidFast: no playable stream found for {select_title.name}")
        return None

    path_components, filename = map_movie_path(select_title.name, getattr(select_title, "year", None))
    movie_path = movie_folder(*path_components)

    def _refresh() -> str | None:
        fresh = client.get_stream("movie", media_id, preferred_server=stream.server_name)
        return fresh.url if fresh else None

    return _download_stream(stream, movie_path, filename, _refresh)


def download_episode(obj_episode, index_season_selected: int, index_episode_selected: int, scrape_serie: GetSerieInfo):
    """Download a single episode from VidFast."""
    start_message()
    print_episode_header(scrape_serie.series_name, obj_episode.name, index_season_selected, index_episode_selected)

    client = get_client()
    preferred = _preferred_server()
    stream = client.get_stream(
        "tv",
        scrape_serie.media_id,
        season=index_season_selected,
        episode=index_episode_selected,
        preferred_server=preferred,
    )
    if not stream:
        console.print(
            f"[red][!][/red] VidFast: no playable stream found for "
            f"{scrape_serie.series_name} S{index_season_selected:02d}E{index_episode_selected:02d}"
        )
        return None

    path_components, filename = map_episode_path(
        scrape_serie.series_name,
        getattr(scrape_serie, "year", None),
        index_season_selected,
        index_episode_selected,
        obj_episode.name,
    )
    episode_path = series_folder(*path_components)

    def _refresh() -> str | None:
        fresh = client.get_stream(
            "tv",
            scrape_serie.media_id,
            season=index_season_selected,
            episode=index_episode_selected,
            preferred_server=stream.server_name,
        )
        return fresh.url if fresh else None

    return _download_stream(stream, episode_path, filename, _refresh)


def download_series(
    select_title: Entries,
    season_selection: str | None = None,
    episode_selection: str | None = None,
    scrape_serie: GetSerieInfo | None = None,
) -> None:
    """Download a TV series (or selected seasons/episodes) from VidFast."""
    start_message()
    media_id = _media_id_of(select_title)
    if not media_id:
        logger.error(f"[VidFast] Missing media ID for series '{select_title.name}'")
        return

    if scrape_serie is None:
        scrape_serie = GetSerieInfo(
            media_id=media_id,
            series_name=select_title.name,
            year=getattr(select_title, "year", None),
            tmdb_id=getattr(select_title, "tmdb_id", None),
        )
        scrape_serie.getNumberSeason()

    seasons_count = len(scrape_serie.seasons_manager)
    if seasons_count == 0:
        console.print(f"[red][!][/red] VidFast: no seasons found for {select_title.name}")
        return

    def download_episode_callback(season_number: int, download_all: bool, episode_selection: str | None = None):
        def download_video_callback(obj_episode, season_idx, episode_idx):
            return download_episode(obj_episode, season_idx, episode_idx, scrape_serie)

        process_episode_download(
            index_season_selected=season_number,
            scrape_serie=scrape_serie,
            download_video_callback=download_video_callback,
            download_all=download_all,
            episode_selection=episode_selection,
        )

    process_season_selection(
        scrape_serie=scrape_serie,
        seasons_count=seasons_count,
        season_selection=season_selection,
        episode_selection=episode_selection,
        download_episode_callback=download_episode_callback,
    )
