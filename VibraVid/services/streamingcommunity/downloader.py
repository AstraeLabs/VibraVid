# 25.12.26

"""StreamingCommunity download flow for the current platform (streaming-communityz.life).

The vidxgo player replaced the old vixcloud iframe: the manifest is resolved by
VibraVid.player.vidxgo.VidXGoSource (player API -> embed page -> ticket -> token -> HLS master).
The master playlist already embeds every audio track, so the native -sa/-ss filters apply
directly and no per-catalog playlist is needed anymore.
"""

import logging
import os

from rich.console import Console

from VibraVid.core.downloader import HLS_Downloader
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.player.vidxgo import VidXGoSource
from VibraVid.provider.tmdb import tmdb_client
from VibraVid.services._base import (
    Entries,
    movie_folder,
    print_download_header,
    print_episode_header,
    series_folder,
    site_constants,
)
from VibraVid.services._base.tv_display_manager import map_episode_path, map_movie_path
from VibraVid.services._base.tv_download_manager import process_episode_download, process_season_selection
from VibraVid.utils import config_manager, start_message

from .scrapper import GetSerieInfo

console = Console()
logger = logging.getLogger(__name__)
extension_output = config_manager.config.get("PROCESS", "extension")


def _resolve_playlist(source: VidXGoSource, season: int | None = None, episode: int | None = None):
    """Resolve the HLS master playlist, printing a clear error when the chain fails."""
    try:
        return source.resolve(season=season, episode=episode)
    except Exception as e:
        logger.error(f"Manifest resolution failed: {e}")
        console.print(f"[red]Error: could not resolve the video stream ({e})")
        return None, None


def download_film(select_title: Entries) -> str:
    """
    Downloads a film using the provided Entries information.
    """
    start_message()
    skip_ts = bool((context_tracker.site_options or {}).get("skip_ts"))

    scraper = None
    if skip_ts or tmdb_client.api_key:
        scraper = GetSerieInfo(
            site_constants.FULL_URL,
            media_id=select_title.id,
            series_name=select_title.slug,
            year=select_title.year,
            series_display_name=select_title.name,
            tmdb_id=select_title.tmdb_id,
        )

    if skip_ts and scraper is not None and scraper.is_cam():
        console.print(f"[yellow][SKIP] Download aborted: TS/CAM version detected for '{select_title.name}'")
        return None

    print_download_header(select_title)

    source = VidXGoSource(site_constants.FULL_URL, select_title.id)
    master_playlist, headers = _resolve_playlist(source)
    if master_playlist is None:
        return None

    # Define the filename and path for the downloaded film
    path_components, filename = map_movie_path(select_title.name, select_title.year)
    movie_path = movie_folder(*path_components)
    movie_name = f"{filename}.{extension_output}"

    return HLS_Downloader(
        m3u8_url=master_playlist,
        headers=headers,
        output_path=os.path.join(movie_path, movie_name),
        manifest_refresh_fn=source.refresh_manifest,
    ).start()


def download_episode(obj_episode, index_season_selected, index_episode_selected, scrape_serie, video_source) -> str:
    """
    Downloads a specific episode from the selected season.
    """
    start_message()
    series_display = getattr(scrape_serie, "series_display_name", None) or scrape_serie.series_name
    print_episode_header(series_display, obj_episode.name, index_season_selected, index_episode_selected)

    # Define filename and path for the downloaded video
    path_components, filename = map_episode_path(
        series_display,
        getattr(scrape_serie, "year", None),
        index_season_selected,
        index_episode_selected,
        obj_episode.name,
    )
    episode_path = series_folder(*path_components)
    episode_name = f"{filename}.{extension_output}"

    master_playlist, headers = _resolve_playlist(
        video_source, season=index_season_selected, episode=obj_episode.number
    )
    if master_playlist is None:
        return None

    return HLS_Downloader(
        m3u8_url=master_playlist,
        headers=headers,
        output_path=os.path.join(episode_path, episode_name),
        manifest_refresh_fn=video_source.refresh_manifest,
    ).start()


def download_series(
    select_season: Entries, season_selection: str = None, episode_selection: str = None, scrape_serie=None
) -> None:
    """
    Handle downloading a complete series.
    """
    start_message()
    video_source = VidXGoSource(site_constants.FULL_URL, select_season.id)

    if scrape_serie is None:
        scrape_serie = GetSerieInfo(
            site_constants.FULL_URL,
            select_season.id,
            select_season.slug,
            select_season.year,
            select_season.provider_language,
            series_display_name=select_season.name,
            tmdb_id=select_season.tmdb_id,
        )
        scrape_serie.getNumberSeason()
        scrape_serie.series_display_name = select_season.name
    seasons_count = len(scrape_serie.seasons_manager)

    def download_episode_callback(season_number: int, download_all: bool, episode_selection: str = None):
        """Callback to handle episode downloads for a specific season"""

        def download_video_callback(obj_episode, season_idx, episode_idx):
            return download_episode(obj_episode, season_idx, episode_idx, scrape_serie, video_source)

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
