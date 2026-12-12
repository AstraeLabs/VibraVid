# 09.12.26

import os

from rich.console import Console

from VibraVid.core.downloader import DASH_Downloader, HLS_Downloader
from VibraVid.core.downloader.base import DownloadResult
from VibraVid.core.drm.system import DRMType
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services._base import Entries, movie_folder, print_download_header, print_episode_header, series_folder
from VibraVid.services._base.tv_display_manager import map_episode_path, map_movie_path
from VibraVid.services._base.tv_download_manager import process_episode_download, process_season_selection
from VibraVid.utils import config_manager, start_message

from . import client
from .scrapper import GetSerieInfo, extract_watch_target

console = Console()
extension_output = config_manager.config.get("PROCESS", "extension", default="mkv")


def _preferred_protocol() -> str:
    protocol = str((context_tracker.site_options or {}).get("protocol") or "dash").strip().lower()
    return protocol if protocol in ("dash", "hls") else "dash"


def _content_ref(entries: Entries) -> str | None:
    """Resolve an entry to a VOD ratingKey or slug identifier."""
    entry_id = str(getattr(entries, "id", None) or "").strip()
    if entry_id and (client.is_rating_key(entry_id) or ":" in entry_id):
        return entry_id

    slug = getattr(entries, "slug", None)
    if not slug and getattr(entries, "url", None):
        target = extract_watch_target(entries.url)
        slug = target[1] if target else None

    if slug:
        kind = "movie" if str(getattr(entries, "type", "")).lower() == "movie" else "show"
        return client.slug_identifier(kind, slug)

    return entry_id or None


def _download(identifier: str, output_path: str) -> DownloadResult:
    """Download a Plex title, including Widevine-protected streams."""
    try:
        playback = client.get_playback(identifier, protocol=_preferred_protocol())
    except Exception as e:
        console.print(f"[red]Error getting playback URL: {e}")
        return DownloadResult(None, True)

    if not playback:
        console.print(f"[red]Error: no playable stream found for '{identifier}'")
        return DownloadResult(None, True)

    manifest_url = playback["url"]
    protocol = playback["protocol"]
    license_url = playback.get("license_url")
    license_headers = playback.get("license_headers")

    # Keep CDN segment headers lean; manifest URLs and license headers carry Plex auth.
    cdn_headers = {
        "Origin": "https://watch.plex.tv",
        "Referer": "https://watch.plex.tv/",
        "Accept": "*/*",
    }

    if protocol == "dash":
        return DASH_Downloader(
            mpd_url=manifest_url,
            mpd_headers=cdn_headers,
            license_url=license_url,
            license_headers=license_headers,
            output_path=output_path,
            drm_preference=DRMType.WIDEVINE,
        ).start()

    return HLS_Downloader(
        m3u8_url=manifest_url,
        headers=cdn_headers,
        license_url=license_url,
        license_headers=license_headers,
        output_path=output_path,
        drm_preference=DRMType.WIDEVINE,
    ).start()


def download_film(select_title: Entries) -> DownloadResult:
    """Download a Plex AVOD movie."""
    start_message()
    print_download_header(select_title)

    identifier = _content_ref(select_title)
    if not identifier:
        console.print("[red]Error: Could not resolve a content identifier from the selected title")
        return DownloadResult(None, True)

    path_components, filename = map_movie_path(select_title.name, getattr(select_title, "year", None))
    movie_path = movie_folder(*path_components)
    output_path = os.path.join(movie_path, f"{filename}.{extension_output}")

    return _download(identifier, output_path)


def download_episode(obj_episode, index_season_selected, index_episode_selected, scrape_serie) -> DownloadResult:
    """Download a specific episode from the specified season."""
    start_message()
    print_episode_header(scrape_serie.series_name, obj_episode.name, index_season_selected, index_episode_selected)

    identifier = str(getattr(obj_episode, "id", None) or "").strip()
    if not identifier:
        console.print("[red]Error: episode has no ratingKey")
        return DownloadResult(None, True)

    path_components, filename = map_episode_path(
        scrape_serie.series_name,
        getattr(scrape_serie, "year", None),
        index_season_selected,
        index_episode_selected,
        obj_episode.name,
    )
    episode_path = series_folder(*path_components)
    output_path = os.path.join(episode_path, f"{filename}.{extension_output}")

    return _download(identifier, output_path)


def download_series(
    select_season: Entries, season_selection: str = None, episode_selection: str = None, scrape_serie=None
) -> None:
    """Handle downloading a complete Plex AVOD series."""
    start_message()
    if scrape_serie is None:
        rating_key = str(getattr(select_season, "id", None) or "")
        scrape_serie = GetSerieInfo(
            url=getattr(select_season, "url", None),
            slug=getattr(select_season, "slug", None),
            rating_key=rating_key if client.is_rating_key(rating_key) else None,
            series_name=getattr(select_season, "name", None),
            year=getattr(select_season, "year", None),
        )
        scrape_serie.getNumberSeason()

    # Preserve the season/episode from a pasted episode URL unless overridden.
    if season_selection is None and getattr(scrape_serie, "target_season", None) is not None:
        season_selection = str(scrape_serie.target_season)
    if episode_selection is None and getattr(scrape_serie, "target_episode", None) is not None:
        episode_selection = str(scrape_serie.target_episode)

    seasons_count = len(scrape_serie.seasons_manager)

    def download_episode_callback(season_number: int, download_all: bool, episode_selection: str = None):
        """Callback to handle episode downloads for a specific season"""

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
