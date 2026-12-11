# 09.10.26

import logging
import os

from rich.console import Console

from VibraVid.core.downloader import DASH_Downloader, HLS_Downloader
from VibraVid.core.downloader.base import DownloadResult
from VibraVid.core.drm.system import DRMType
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.language import canonical_iso639_2
from VibraVid.core.utils.selector import FilterSpec, filter_language_order
from VibraVid.core.utils.subtitle_flags import external_subtitle_track, flags_from_kind
from VibraVid.core.utils.track_order import effective_select_filter
from VibraVid.services._base import Entries, movie_folder, print_download_header, print_episode_header, series_folder
from VibraVid.services._base.tv_display_manager import map_episode_path, map_movie_path
from VibraVid.services._base.tv_download_manager import process_episode_download, process_season_selection
from VibraVid.utils import config_manager, start_message

from . import client as api
from .manifest_builder import add_audio
from .scrapper import GetSerieInfo

console = Console()
logger = logging.getLogger(__name__)
extension_output = config_manager.config.get("PROCESS", "extension")


def _options() -> dict:
    return context_tracker.site_options or {}


def _audio_languages(market: str | None, detail: dict | None) -> list[str]:
    """Languages to ask for (Rakuten streams one per request), the first gives the video: --audio-lang, else the offered ones that the GUI choice / select_audio names, every one if it names none of them. The selector then picks the tracks as for any service."""
    requested = _options().get("audio_lang")
    offered = api.audio_languages(market, detail)
    select_audio = effective_select_filter("audio")
    by_code = {canonical_iso639_2(language): language for language in offered}
    named = [canonical_iso639_2(token) for token in filter_language_order(select_audio, "audio")]

    if requested:
        return [requested.upper()]
    if not named and not FilterSpec.parse(select_audio, "audio").select_all:
        return offered[:1]  # "best", "false", a codec...: the main language
    return [by_code[code] for code in dict.fromkeys(named) if code in by_code] or offered


def _request_stream(kind: str, args: tuple, market: str | None, detail: dict | None = None) -> dict:
    """Stream request asking for every subtitle ('MIS'); a title that offers only some (e.g. burnt-in ITA) rejects it, so retry with the ones it lists."""
    request = api.get_avod_streaming if kind == "avod" else api.get_me_streaming
    audio_quality = str(_options().get("audio_quality") or "2.0")
    if audio_quality not in ("2.0", "5.1"):
        audio_quality = "2.0"
    try:
        stream = request(*args, market=market, audio_quality=audio_quality)
    except Exception as e:
        offered = api.subtitle_languages(market, detail)
        if "invalid.subtitle_language" not in str(e) or not offered:
            raise
        logger.warning(f"Subtitle language 'MIS' rejected, retrying with {offered[0]}")
        stream = request(*args, market=market, subtitle_language=offered[0], audio_quality=audio_quality)

    if stream.get("burnt_subtitle_language") and not stream.get("all_subtitles"):
        console.print(f"[yellow]Subtitles ({stream['burnt_subtitle_language']}) are burnt into the video: no separate subtitle track exists.")
    return stream


def _subtitle_tracks(stream_info: dict) -> list[dict]:
    tracks = []
    for sub in stream_info.get("all_subtitles") or []:
        url = sub.get("url")
        if not url:
            continue

        fmt = str(sub.get("format") or "vtt").strip("[]' ").lower() or "vtt"
        locale = (sub.get("locale") or sub.get("language") or "und").lower()
        flags = flags_from_kind(str(sub.get("subtitle_type") or ""), forced=bool(sub.get("forced")))
        label = str(sub.get("language") or locale).upper()
        tracks.append(external_subtitle_track(url, locale, fmt, label, flags))
    return tracks


def _request_title(kind: str, content_id: str, content_type: str, market: str | None, detail: dict | None) -> tuple[dict, str]:
    """(stream of the first language, its MPD with the audio of the others added): every language has the same KID, so that stream's license opens them all."""
    opts = _options()
    quality = (opts.get("quality") or "FHD").upper()
    device = (opts.get("device") or "lgui40").lower()
    main, mpd = None, ""

    for language in _audio_languages(market, detail):
        try:
            stream = _request_stream(kind, (content_id, content_type, language, quality, device), market, detail)
            text = api.get_mpd_text(stream["url"])
            mpd = add_audio(mpd, text) if main else text
            main = main or stream
        except Exception as e:
            if main is None:
                raise
            console.print(f"[yellow]Audio {language} not available, skipped: {e}")
    return main, mpd


def _dash_download(stream: dict, output_path: str, mpd: str | None = None, subs: list | None = None) -> DownloadResult:
    license_url = stream.get("license_url")
    certificate = None
    if api.is_playready_license(license_url):
        drm = DRMType.PLAYREADY
        license_headers = api.playready_license_headers(api.streaming_uuid(stream))
    else:
        drm = DRMType.WIDEVINE
        license_headers = api.widevine_license_headers()
        certificate = api.widevine_service_certificate(license_url) if license_url else None

    return DASH_Downloader(
        mpd_url=stream["url"],
        mpd_content=mpd,
        mpd_headers=api.mpd_headers(),
        output_path=output_path,
        license_url=license_url,
        license_headers=license_headers,
        license_certificate=certificate,
        drm_preference=drm,
        other_tracks=subs or None,
    ).start()


def _movie_detail(movie_id: str, market: str | None) -> dict:
    try:
        return api.get_movie_detail(movie_id, market)
    except Exception as e:
        console.print(f"[yellow]Detail lookup failed for '{movie_id}': {e} — trying AVOD.")
        return {}


def _stream_failure(title: str, kind: str, price: str, error: Exception) -> DownloadResult:
    """The failed stream request as a visible, reasoned result (rent/buy titles play only for the account that owns them)."""
    if kind == "avod" or not any(marker in str(error) for marker in ("no_active_right", "No rights for")):
        message = f"Error getting stream: {error}"
    else:
        cost = f" ({price})" if price else ""
        message = (
            f"'{title}' is not free on Rakuten TV{cost}: it plays only with an account that rented or bought it "
            f"(email/password under [rakutentv] in login.toml). {error}"
        )
    return DownloadResult(None, True, message)


def download_film(select_title: Entries) -> DownloadResult:
    start_message()
    print_download_header(select_title)

    content_id = getattr(select_title, "id", None) or getattr(select_title, "slug", None)
    if not content_id:
        console.print("[red]Error: missing Rakuten content id.")
        return DownloadResult(None, True)

    market = getattr(select_title, "market", None)
    detail = _movie_detail(content_id, market)
    kind = getattr(select_title, "kind", None) or (api.purchase_kind(detail) if detail else "avod")
    if kind != "avod":
        console.print(f"[cyan]Title kind: {kind} — using authenticated /me streaming.")

    try:
        stream, mpd = _request_title(kind, content_id, "movies", market, detail)
    except Exception as e:
        return _stream_failure(select_title.name, kind, api.price_label(detail), e)

    path_components, filename = map_movie_path(select_title.name, getattr(select_title, "year", None))
    output_path = os.path.join(movie_folder(*path_components), f"{filename}.{extension_output}")
    return _dash_download(stream, output_path, mpd, _subtitle_tracks(stream))


def download_episode(obj_episode, index_season_selected, index_episode_selected, scrape_serie):
    start_message()
    print_episode_header(scrape_serie.series_name, obj_episode.name, index_season_selected, index_episode_selected)

    path_components, filename = map_episode_path(
        scrape_serie.series_name,
        getattr(scrape_serie, "year", None),
        index_season_selected,
        index_episode_selected,
        obj_episode.name,
    )
    output_path = os.path.join(series_folder(*path_components), f"{filename}.{extension_output}")
    kind = getattr(scrape_serie, "kind", "avod")
    market = getattr(scrape_serie, "market", None)

    try:
        stream, mpd = _request_title(kind, obj_episode.id, "episodes", market, getattr(obj_episode, "detail", None))
    except Exception as e:
        return _stream_failure(obj_episode.name, kind, "", e)

    return _dash_download(stream, output_path, mpd, _subtitle_tracks(stream))


def download_series(
    select_season: Entries, season_selection: str = None, episode_selection: str = None, scrape_serie=None
) -> None:
    start_message()
    if scrape_serie is None:
        scrape_serie = GetSerieInfo(
            getattr(select_season, "id", None) or select_season.slug,
            select_season.name,
            getattr(select_season, "year", None),
            getattr(select_season, "market", None),
        )
        scrape_serie.getNumberSeason()
        scrape_serie.load_stream_info()
    seasons_count = len(scrape_serie.seasons_manager)

    def download_episode_callback(season_number: int, download_all: bool, episode_selection: str = None):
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


def download_live(select_title: Entries):
    start_message()
    print_download_header(select_title)

    content_id = getattr(select_title, "id", None)
    if not content_id:
        console.print("[red]Error: missing channel id.")
        return DownloadResult(None, True)

    try:
        stream = api.get_live_streaming(content_id, market=getattr(select_title, "market", None))
    except Exception as e:
        console.print(f"[red]Error getting live stream: {e}")
        return DownloadResult(None, True)

    url = stream.get("url") or ""
    path_components, filename = map_movie_path(select_title.name, getattr(select_title, "year", None))
    output_path = os.path.join(movie_folder(*path_components), f"{filename}.{extension_output}")

    if ".mpd" in url:
        return _dash_download(stream, output_path)
    return HLS_Downloader(m3u8_url=url, output_path=output_path).start()
