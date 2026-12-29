# 3.12.23

import logging
import os

from rich.console import Console

from VibraVid.core.downloader import HLS_Downloader
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.audio_selection import matches_audio_language, requested_audio_languages
from VibraVid.player.vixcloud import ENABLE_VIXCLOUD_API_V2, VideoSource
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

from .audio import download_audio_options
from .scrapper import GetSerieInfo

console = Console()
logger = logging.getLogger(__name__)
extension_output = config_manager.config.get("PROCESS", "extension")


def _catalog_playlist(language, title_id, episode_id=None, tmdb_data=None):
    source = VideoSource(
        f"{site_constants.FULL_URL.rstrip('/')}/{language}",
        episode_id is not None,
        title_id,
        tmdb_data=tmdb_data,
    )
    source.episode_id = episode_id if episode_id is not None else title_id
    if not tmdb_data or not ENABLE_VIXCLOUD_API_V2:
        source.get_iframe(source.episode_id)
    source.get_content()
    playlist = source.get_playlist()
    if not playlist:
        raise ValueError("The selected audio source did not return a video")
    return playlist, source.headers


def download_film(select_title: Entries) -> str:
    """
    Downloads a film using the provided Entries information.
    """
    start_message()
    requested = requested_audio_languages()
    catalogs = select_title.catalog_languages or [select_title.provider_language]
    language = next((lang for wanted in requested for lang in catalogs
                     if matches_audio_language([lang], wanted)), select_title.provider_language)
    skip_ts = bool((context_tracker.site_options or {}).get("skip_ts"))

    site_tmdb_id = getattr(select_title, "tmdb_id", None)
    scraper = None
    if skip_ts or not site_tmdb_id:
        scraper = GetSerieInfo(
            f"{site_constants.FULL_URL}/{select_title.provider_language}",
            media_id=select_title.id,
            series_name=select_title.slug,
        )

    if skip_ts and scraper is not None and scraper.is_cam():
        console.print(f"[yellow][SKIP] Download aborted: TS/CAM version detected for '{select_title.name}'")
        return None

    print_download_header(select_title)

    tmdb_data = None
    if not site_tmdb_id and scraper is not None:
        try:
            site_tmdb_id = scraper.get_tmdb_id()
        except Exception:
            site_tmdb_id = None

    if site_tmdb_id:
        logger.info(f"Using provider-supplied TMDB id {site_tmdb_id} for '{select_title.name}'")
        tmdb_data = {"id": site_tmdb_id}
    elif tmdb_client.api_key is not None:
        result = tmdb_client.get_type_and_id_by_slug_year(
            select_title.slug, select_title.year, "movie", select_title.provider_language
        )
        if result and result.get("id") and result.get("type") == "movie":
            tmdb_data = {"id": result.get("id")}

    # Init class
    video_source = VideoSource(
        f"{site_constants.FULL_URL}/{language}", False, select_title.id, tmdb_data=tmdb_data
    )

    # Retrieve iframe unless the TMDB API V2 resolution path is enabled and available
    if tmdb_data is None or not ENABLE_VIXCLOUD_API_V2:
        video_source.get_iframe(select_title.id)

    video_source.get_content()
    master_playlist = video_source.get_playlist()

    if master_playlist is None:
        console.print("[red]Error: No master playlist found")
        return None

    # Define the filename and path for the downloaded film
    path_components, filename = map_movie_path(select_title.name, select_title.year)
    movie_path = movie_folder(*path_components)
    movie_name = f"{filename}.{extension_output}"

    audio_options = {}
    if context_tracker.audio_filter and not context_tracker.manual_tracks:
        audio_options = download_audio_options(master_playlist, video_source.headers, language, catalogs,
                                               lambda lang: _catalog_playlist(lang, select_title.id, tmdb_data=tmdb_data))
    return HLS_Downloader(m3u8_url=master_playlist, headers=video_source.headers,
                          output_path=os.path.join(movie_path, movie_name), **audio_options).start()


def download_episode(obj_episode, index_season_selected, index_episode_selected, scrape_serie, video_source):
    """
    Downloads a specific episode from the specified season.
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

    language = getattr(obj_episode, "provider_language", None) or scrape_serie.provider_language or "it"
    variants = getattr(obj_episode, "catalog_episodes", {})
    language = next((lang for wanted in requested_audio_languages() for lang in variants
                     if matches_audio_language([lang], wanted)), language)
    episode_id = variants.get(language, obj_episode.id)
    video_source.episode_id = episode_id
    video_source.url = f"{scrape_serie.base_url.rstrip('/')}/{language}"
    video_source.iframe_src = None
    video_source.window_parameter = None

    resolved_via_tmdb = False
    try:
        site_tmdb_id = scrape_serie.get_tmdb_id()
    except Exception:
        site_tmdb_id = None

    if site_tmdb_id:
        logger.info(f"Using provider-supplied TMDB id {site_tmdb_id} for '{scrape_serie.series_name}'")
        video_source.tmdb_id = site_tmdb_id
        video_source.season_number = index_season_selected
        video_source.episode_number = index_episode_selected
        resolved_via_tmdb = True
    elif tmdb_client.api_key is not None:
        series_slug = scrape_serie.series_name.lower().replace(" ", "-").replace("'", "")
        result = tmdb_client.get_type_and_id_by_slug_year(
            str(series_slug), int(scrape_serie.year), "tv", scrape_serie.provider_language
        )

        if result and result.get("id") and result.get("type") == "tv":
            tmdb_id = result.get("id")
            video_source.tmdb_id = tmdb_id
            video_source.season_number = index_season_selected
            video_source.episode_number = index_episode_selected
            resolved_via_tmdb = True

    # Retrieve iframe unless the TMDB API V2 resolution path is enabled and available
    if not resolved_via_tmdb or not ENABLE_VIXCLOUD_API_V2:
        video_source.get_iframe(episode_id)

    video_source.get_content()
    master_playlist = video_source.get_playlist()

    if master_playlist is None:
        console.print("[red]Error: No master playlist found")
        return None

    # Download the episode
    audio_options = {}
    if context_tracker.audio_filter and not context_tracker.manual_tracks:
        catalogs = list(variants) or [language]
        ep_tmdb_data = (
            {"id": video_source.tmdb_id, "s": index_season_selected, "e": index_episode_selected}
            if resolved_via_tmdb and video_source.tmdb_id
            else None
        )
        audio_options = download_audio_options(master_playlist, video_source.headers, language, catalogs,
                         lambda lang: _catalog_playlist(lang, video_source.media_id, variants.get(lang, episode_id), tmdb_data=ep_tmdb_data))
    return HLS_Downloader(m3u8_url=master_playlist, headers=video_source.headers,
                          output_path=os.path.join(episode_path, episode_name), **audio_options).start()


def download_series(
    select_season: Entries, season_selection: str = None, episode_selection: str = None, scrape_serie=None
) -> None:
    """
    Handle downloading a complete series.
    """
    start_message()
    video_source = VideoSource(f"{site_constants.FULL_URL}/{select_season.provider_language}", True, select_season.id)

    if scrape_serie is None:
        from . import _effective_languages

        scrape_serie = GetSerieInfo(
            f"{site_constants.FULL_URL}/{select_season.provider_language}",
            select_season.id,
            select_season.slug,
            select_season.year,
            select_season.provider_language,
            series_display_name=select_season.name,
            languages=_effective_languages(),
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
