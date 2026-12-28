# 11.03.24

import logging
import os

from rich.console import Console
from rich.prompt import Prompt

from VibraVid.core.downloader import HLS_Downloader, MP4_Downloader
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.audio_selection import language_code
from VibraVid.player.vixcloud import VideoSourceAnime
from VibraVid.services._base import Entries, anime_folder, movie_folder, print_episode_header, site_constants
from VibraVid.services._base.tv_display_manager import manage_selection, map_episode_path, map_movie_path
from VibraVid.services._base.tv_download_manager import _is_user_stop_requested
from VibraVid.utils import config_manager, os_manager, start_message
from VibraVid.utils.media.anime_naming import library_episode, resolve_placement

from .audio import lightest_rendition, plan_audio, strict_audio_selection, wanted_audio_languages
from .scrapper import ScrapeSerieAnime

console = Console()
logger = logging.getLogger(__name__)
msg = Prompt()
extension_output = config_manager.config.get("PROCESS", "extension")
DOWNOAD_HLS = True
KILL_HANDLER = False


def download_film(select_title: Entries):
    """
    Downloads a film using the provided Entries information.
    """
    scrape_serie = ScrapeSerieAnime(site_constants.FULL_URL)
    video_source = VideoSourceAnime(site_constants.FULL_URL)

    # Set up video source (only configure scrape_serie now)
    scrape_serie.setup(None, select_title.id, select_title.slug)
    scrape_serie.is_series = False
    scrape_serie.movie_identity = (select_title.name or select_title.slug, getattr(select_title, "year", None))
    obj_episode = scrape_serie.get_info_episode(0)
    return download_episode(obj_episode, 0, scrape_serie, video_source)


def download_episode(obj_episode, index_select, scrape_serie, video_source, season_number=1):
    """
    Downloads a specific episode from the specified season.
    """
    start_message()
    print_episode_header(scrape_serie.series_name, episode=obj_episode.number)

    # Every dub is its own video: the first requested language gives the video, the others add only their audio
    raw_videos = scrape_serie.get_episode_videos(index_select) if hasattr(scrape_serie, "get_episode_videos") else {}
    videos = raw_videos if isinstance(raw_videos, dict) else {}
    primary, extras = plan_audio(list(videos), wanted_audio_languages(), strict=strict_audio_selection())
    if videos and primary is None:
        console.print("[yellow]No requested audio language is available for this episode; skipped.")
        return None
    if context_tracker.manual_tracks:
        extras = []

    hls_source = None
    if extras:
        hls_source = _vixcloud_playlist(scrape_serie, videos[primary])
        if not hls_source:
            console.print(f"[yellow]Audio {', '.join(extras)} unavailable for this episode: downloading {primary} only.")
            extras = []

    mp4_url = None
    if not hls_source:
        mp4_url = (
            scrape_serie.get_video_url(obj_episode.id, prefer_language=primary or "ita")
            if hasattr(scrape_serie, "get_video_url") else None
        )
        if not isinstance(mp4_url, str) or not mp4_url.startswith("http"):
            mp4_url = None
    
    if not mp4_url and not hls_source:
        if primary:
            hls_source = _vixcloud_playlist(scrape_serie, videos[primary])
        else:
            try:
                video_source.get_embed(obj_episode.id, not DOWNOAD_HLS)
                if video_source.master_playlist:
                    hls_source = (video_source.master_playlist, dict(video_source.headers))
            except Exception as error:
                logger.error(f"[animeunity] No video source for episode {obj_episode.id}: {error}")
        if not hls_source and DOWNOAD_HLS:
            logger.error(f"[animeunity] No video source for episode {obj_episode.id}")
            return None

    other_tracks = []
    for language in extras:
        track = _audio_only_track(scrape_serie, language, videos[language])
        if track:
            other_tracks.append(track)
        else:
            console.print(f"[yellow]Audio {language} unavailable for this episode: skipped.")

    if scrape_serie.is_series:
        if isinstance(obj_episode.number, str) and "-" in obj_episode.number:
            console.print(f"[red]Warning: [yellow]Episode number '{obj_episode.number}' contains a hyphen. Using the first part as the episode number.")
            provider_number = int(float(obj_episode.number.split("-")[0]))
        elif isinstance(obj_episode.number, (int, float, str)):
            provider_number = int(float(obj_episode.number))
        else:
            provider_number = 1

        # A "Part 2" continues the numbering of its TMDB season, a special gets its S00 slot
        series_name, series_year = getattr(scrape_serie, "series_identity", None) or (scrape_serie.series_name, None)
        episode_number = library_episode(
            provider_number,
            season=season_number,
            offset=getattr(scrape_serie, "episode_offset", 0),
            key=getattr(scrape_serie, "anime_key", None),
            season_dir=lambda: os_manager.get_sanitize_path(anime_folder(*map_episode_path(
                series_name=series_name, series_year=series_year, season_number=season_number,
                episode_number=provider_number, episode_name=f"Episode {provider_number}", absolute_number=provider_number,
            )[0])),
        )
        episode_name = f"Episode {obj_episode.number}" if episode_number == provider_number else f"Episode {episode_number}"

        # Add episode information to context tracker
        context_tracker.season = season_number
        context_tracker.episode = episode_number
        context_tracker.episode_name = episode_name

        path_components, filename = map_episode_path(
            series_name=series_name,
            series_year=series_year,
            season_number=season_number,
            episode_number=episode_number,
            episode_name=episode_name,
            absolute_number=episode_number,
        )
        mp4_path = os_manager.get_sanitize_path(anime_folder(*path_components))
        mp4_name = filename
    else:
        movie_name, movie_year = getattr(scrape_serie, "movie_identity", (scrape_serie.series_name, None))
        path_components, filename = map_movie_path(movie_name, movie_year)
        mp4_path = os_manager.get_sanitize_path(movie_folder(*path_components))
        mp4_name = filename

    # Create output folder
    os_manager.create_path(mp4_path)

    # Start downloading
    if mp4_url:
        expected_lang = language_code(primary) if primary else None
        return MP4_Downloader(url=mp4_url, path=os.path.join(mp4_path, f"{mp4_name}.mp4"), expected_language=expected_lang)
    if not DOWNOAD_HLS:
        return MP4_Downloader(url=str(video_source.src_mp4).strip(), path=os.path.join(mp4_path, f"{mp4_name}.mp4"))

    master_playlist, headers = hls_source
    audio_options = {}
    if other_tracks:
        audio_options = {
            "other_tracks": other_tracks,
            "embedded_audio_language": language_code(primary),
            "required_audio_languages": [language_code(primary), *(track["language"] for track in other_tracks)],
        }
    return HLS_Downloader(
        m3u8_url=master_playlist,
        headers=headers,
        output_path=os.path.join(mp4_path, f"{mp4_name}.{extension_output}"),
        **audio_options,
    ).start()


def _vixcloud_playlist(scrape_serie, video_id) -> tuple[str, dict] | None:
    """(master playlist, headers) of one language video, from the signed player url in its episode page."""
    embed_url = scrape_serie.get_embed_url(video_id)
    if not embed_url:
        return None
    source = VideoSourceAnime(site_constants.FULL_URL)
    page_url = f"{scrape_serie.url}/anime/{scrape_serie.media_id}-{scrape_serie.series_name}/{video_id}"
    try:
        master_playlist = source.load_embed(embed_url, page_url)
    except Exception as error:
        logger.error(f"[animeunity] player of video {video_id} failed: {error}")
        return None
    return (master_playlist, dict(source.headers)) if master_playlist else None


def _audio_only_track(scrape_serie, language: str, video_id) -> dict | None:
    """Other track carrying only the audio of *language*, from the lightest rendition of its own video."""
    resolved = _vixcloud_playlist(scrape_serie, video_id)
    if not resolved:
        return None
    master_playlist, headers = resolved
    try:
        playlist = lightest_rendition(master_playlist, headers)
    except Exception as error:
        logger.error(f"[animeunity] {language} playlist unreadable: {error}")
        return None
    if not playlist:
        return None
    return {"type": "audio", "language": language_code(language), "url": playlist, "headers": headers, "single_audio": True}


def _get_episode_by_number_or_index(scrape_serie, episode_number: int):
    """Return the episode whose provider number matches, falling back to list index.

    AnimeUnity episode lists can contain entries whose displayed episode number
    does not match their zero-based position, so ARR's explicit episode number
    should be matched against the provider metadata first.
    """
    if getattr(scrape_serie, "episodes_cache", None) is None:
        scrape_serie._fetch_all_episodes()

    for index, episode in enumerate(scrape_serie.episodes_cache or []):
        raw_number = episode.get("number")
        try:
            current_number = int(float(str(raw_number).split("-")[0]))
        except (TypeError, ValueError):
            continue
        if current_number == episode_number:
            return scrape_serie.get_info_episode(index), index

    fallback_index = episode_number - 1
    return scrape_serie.get_info_episode(fallback_index), fallback_index


def download_series(
    select_title: Entries, season_selection: str = None, episode_selection: str = None, scrape_serie=None
):
    """
    Handle downloading a complete series.
    """
    start_message()
    if scrape_serie is None:
        scrape_serie = ScrapeSerieAnime(site_constants.FULL_URL)
        scrape_serie.setup(None, select_title.id, select_title.slug)

    # One folder for every season/part/dub of the show, named after TMDB or IMDb via the MAL/AniList crosswalk (the year only in %(series_year))
    mal_id, anilist_id = getattr(select_title, "mal_id", None), getattr(select_title, "anilist_id", None)
    if not (mal_id or anilist_id) and hasattr(scrape_serie, "get_external_ids"):
        mal_id, anilist_id = scrape_serie.get_external_ids()
    # A GUI group hands the show's folder to the titles the crosswalk does not know, so they join it
    folder = getattr(select_title, "series_folder", None) or (None, None)
    placement = resolve_placement(
        folder[0] or getattr(select_title, "name", None) or scrape_serie.series_name,
        mal_id=mal_id,
        anilist_id=anilist_id,
        tmdb_id=getattr(select_title, "tmdb_id", None),
        fallback_year=folder[1] or getattr(select_title, "year", None),
        requested_season=int(season_selection) if str(season_selection or "").isdigit() and int(season_selection) > 0 else 1,
    )
    scrape_serie.series_identity = (placement.series_name, placement.series_year)
    scrape_serie.episode_offset = placement.offset
    scrape_serie.anime_key = placement.key
    season_number = placement.season

    video_source = VideoSourceAnime(site_constants.FULL_URL)

    # Get episode information
    episoded_count = scrape_serie.get_count_episodes()
    console.print(f"\n[green]Episodes count: [red]{episoded_count}")

    # Display episodes list and get user selection
    if episode_selection is None:
        last_command = msg.ask("\n[cyan]Insert media [red]index [yellow]or [red]* [cyan]to download all media [yellow]or [red]1-2 [cyan]or [red]3-* [cyan]for a range of media")
    else:
        last_command = episode_selection

    # Manage user selection
    list_episode_select = manage_selection(last_command, episoded_count)

    def unpack_download_result(result):
        if isinstance(result, tuple):
            if len(result) == 3:
                return result
            if len(result) == 2:
                return result[0], result[1], None
        return result, False, None

    # Download selected episodes
    if len(list_episode_select) == 1 and last_command != "*":
        obj_episode, index_select = _get_episode_by_number_or_index(scrape_serie, list_episode_select[0])
        if obj_episode is None:
            return None, False, f"Episode {list_episode_select[0]} not found"
        path, _, msg_error = unpack_download_result(
            download_episode(obj_episode, index_select, scrape_serie, video_source, season_number)
        )

        if msg_error:
            console.print(f"[red]{msg_error}")

        return path

    else:
        for i_episode in list_episode_select:
            if _is_user_stop_requested():
                console.print("[yellow]Download interrupted by user.")
                break

            obj_episode, index_select = _get_episode_by_number_or_index(scrape_serie, i_episode)
            if obj_episode is None:
                console.print(f"[red]Episode {i_episode} not found")
                continue

            try:
                _, _kill, msg_error = unpack_download_result(
                    download_episode(obj_episode, index_select, scrape_serie, video_source, season_number)
                )
            except Exception as e:
                console.print(f"[red]Error in episode {i_episode}: {e}")
                continue

            if msg_error:
                console.print(f"[red]Episode {i_episode}: {msg_error}")

            if _is_user_stop_requested():
                console.print("[yellow]Download interrupted by user.")
                break
