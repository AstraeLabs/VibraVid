# 09.10.26

import logging
import os

from rich.console import Console

from VibraVid.core.downloader import DASH_Downloader, HLS_Downloader
from VibraVid.core.downloader.base import DownloadResult
from VibraVid.core.drm.system import DRMType
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.subtitle_flags import external_subtitle_track, flags_from_kind
from VibraVid.services._base import Entries, movie_folder, print_download_header, print_episode_header, series_folder
from VibraVid.services._base.tv_display_manager import map_episode_path, map_movie_path
from VibraVid.services._base.tv_download_manager import process_episode_download, process_season_selection
from VibraVid.utils import config_manager, start_message

from . import client as api
from .manifest_builder import merge_mpd_audios
from .scrapper import GetSerieInfo

console = Console()
logger = logging.getLogger(__name__)
extension_output = config_manager.config.get("PROCESS", "extension")


def _options() -> dict:
    return context_tracker.site_options or {}


def _requested_audio_languages(detail: dict | None, market: str | None, offered: list[dict] | None = None) -> list[str]:
    """Return ISO639-2 uppercase codes to download, primary first.

    Priority: GUI ``audio_filter`` > ``--audio-lang`` > ``DOWNLOAD.select_audio``.
    A multi-language selection (e.g. ``ita|eng`` or the GUI's "all" expansion
    ``it|en|es|fr``) downloads *every* requested language the title offers;
    ``all`` (or no selection at all) downloads every offered track.
    """
    from VibraVid.core.utils.audio_selection import configured_audio_languages
    from VibraVid.core.utils.language import canonical_iso639_2

    if offered is None:
        offered = api.audio_languages(market, detail)
    offered_codes = list(dict.fromkeys(item["code"] for item in offered))
    market_code = api.audio_language(market, detail)

    def all_offered() -> list[str]:
        if not offered_codes:
            return [market_code]
        # Market language first so the primary stream is the local dub.
        return [market_code, *[c for c in offered_codes if c != market_code]] if market_code in offered_codes else list(offered_codes)

    def to_iso2(codes: list[str]) -> list[str]:
        out = []
        for code in codes:
            iso2 = canonical_iso639_2(code).upper()
            if iso2 and iso2 not in out:
                out.append(iso2)
        return out

    # GUI selection (RunPlan / audio_language_context)
    audio_filter = context_tracker.audio_filter
    if audio_filter == "all":
        return all_offered()
    if audio_filter:
        wanted = to_iso2([c["code"] for c in configured_audio_languages(audio_filter)])
        if wanted:
            picked = [c for c in wanted if not offered_codes or c in offered_codes]
            return picked or all_offered()

    # CLI --audio-lang: exactly that one language
    if _options().get("audio_lang"):
        return [_options()["audio_lang"].upper()]

    # DOWNLOAD.select_audio (CLI default preference list, e.g. "ita|eng")
    raw = str(config_manager.config.get("DOWNLOAD", "select_audio", default="") or "")
    if raw.strip().lower() == "all":
        return all_offered()
    wanted = to_iso2([c["code"] for c in configured_audio_languages(raw)])
    if wanted:
        picked = [c for c in wanted if not offered_codes or c in offered_codes]
        if picked:
            return picked

    # Nothing selected anywhere: every offered track.
    return all_offered()


def _get_primary_audio_language(detail: dict | None, market: str | None) -> str:
    """Get the primary audio language code."""
    langs = _requested_audio_languages(detail, market)
    return langs[0] if langs else api.audio_language(market, detail)


def _resolve_stream(content_id: str, content_type: str, market: str | None = None) -> tuple[dict, str]:
    opts = _options()
    audio = api.audio_language(market, None, opts.get("audio_lang"))
    quality = (opts.get("quality") or "FHD").upper()
    device = (opts.get("device") or "lgui40").lower()
    if device not in api.DEVICES:
        device = "lgui40"

    kind = opts.get("kind") or "avod"
    if content_type in ("movies", "episodes") and kind == "unknown":
        kind = "avod"  # resolved below when detail is available

    if kind == "avod":
        return api.get_avod_streaming(content_id, content_type, audio, quality, device, market=market), kind
    return api.get_me_streaming(content_id, content_type, audio, quality, device, market=market), kind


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


def _extra_audio_spec(stream: dict, lang_code: str) -> dict:
    """``other_tracks`` entry for an extra DASH audio: same MPD shape as the primary, but the license
    request must carry this request's own PlayReady customdata (its streaming UUID)."""
    license_url = stream.get("license_url") or ""
    if api.is_playready_license(license_url):
        license_headers = api.playready_license_headers(api.streaming_uuid(stream))
    else:
        license_headers = api.widevine_license_headers()
    return {
        "url": stream["url"],
        "language": lang_code.lower(),
        "type": "audio",
        "manifest": "dash",
        "license_url": license_url,
        "license_headers": license_headers,
        "headers": api.mpd_headers(),
    }


def _fetch_extra_streams(kind: str, content_id: str, content_type: str, lang_codes: list[str], market: str | None, detail: dict | None) -> list[tuple[str, dict]]:
    """One streaming request per extra audio language; failures are skipped with a warning."""
    if len(lang_codes) <= 1:
        return []
    opts = _options()
    out: list[tuple[str, dict]] = []
    for lang_code in lang_codes[1:]:
        try:
            args = (
                content_id,
                content_type,
                lang_code,
                (opts.get("quality") or "FHD").upper(),
                (opts.get("device") or "lgui40").lower(),
            )
            out.append((lang_code, _request_stream(kind, args, market, detail)))
        except Exception as e:
            console.print(f"[yellow]  ! Failed to get {lang_code} audio: {e}")
    return out


def _merged_mpd(stream: dict, extra_streams: list[tuple[str, dict]]) -> str | None:
    """Fetch every language's MPD and merge their audio AdaptationSets into the primary's (Crunchyroll-style unified manifest)."""
    try:
        primary_text = api.get_mpd_text(stream["url"])
        extra_texts = [api.get_mpd_text(s["url"]) for _, s in extra_streams]
        return merge_mpd_audios(primary_text, extra_texts)
    except Exception as e:
        console.print(f"[yellow]Could not build the unified audio manifest: {e}")
        return None


def _audio_filter_spec(lang_codes: list[str]) -> str:
    """Selector audio filter selecting each requested language (';' groups accumulate picks)."""
    from VibraVid.core.utils.language import resolve_iso639_1

    parts: list[str] = []
    for code in lang_codes:
        iso1 = resolve_iso639_1(code) or code.lower()
        if iso1 and iso1 not in parts:
            parts.append(iso1)
    return ";".join(parts)


def _download_multi_audio(stream: dict, output_path: str, lang_codes: list[str], extra_streams: list[tuple[str, dict]]) -> DownloadResult:
    """Download with every requested audio muxed in. Extra audios merged into one manifest
    are selected by the downloader itself; the separate-track fallback only muxes them when
    the streaming-mux fast path is off."""
    subs = _subtitle_tracks(stream)
    if extra_streams:
        merged = _merged_mpd(stream, extra_streams)
        if merged:
            return _dash_download(
                stream["url"], stream.get("license_url"), api.streaming_uuid(stream), output_path, subs,
                mpd_content=merged, audio_filter_spec=_audio_filter_spec(lang_codes),
            )
        console.print("[yellow]Falling back to separate extra audio tracks.")
        extra_audios = [_extra_audio_spec(s, c) for c, s in extra_streams]
        return _dash_download(
            stream["url"], stream.get("license_url"), api.streaming_uuid(stream), output_path, subs, extra_audios
        )
    return _dash_download(stream["url"], stream.get("license_url"), api.streaming_uuid(stream), output_path, subs)


def _dash_download(mpd_url: str, license_url: str, streaming_id: str, output_path: str, subs: list, extra_audios: list | None = None, mpd_content: str | None = None, audio_filter_spec: str | None = None):
    certificate = None
    if api.is_playready_license(license_url):
        drm = DRMType.PLAYREADY
        license_headers = api.playready_license_headers(streaming_id)
    else:
        drm = DRMType.WIDEVINE
        license_headers = api.widevine_license_headers()
        certificate = api.widevine_service_certificate(license_url) if license_url else None

    other_tracks = subs or []
    if extra_audios:
        other_tracks = other_tracks + extra_audios

    downloader = DASH_Downloader(
        mpd_url=mpd_url,
        mpd_content=mpd_content,
        mpd_headers=api.mpd_headers(),
        output_path=output_path,
        license_url=license_url,
        license_headers=license_headers,
        license_certificate=certificate,
        drm_preference=drm,
        other_tracks=other_tracks or None,
    )
    if audio_filter_spec:
        downloader.custom_filters = {"audio": audio_filter_spec}
    return downloader.start()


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

    audio_langs = _requested_audio_languages(detail, market)
    primary_audio = audio_langs[0] if audio_langs else api.audio_language(market, detail)

    try:
        opts = _options()
        args = (
            content_id,
            "movies",
            primary_audio,
            (opts.get("quality") or "FHD").upper(),
            (opts.get("device") or "lgui40").lower(),
        )
        stream = _request_stream(kind, args, market, detail)
    except Exception as e:
        return _stream_failure(select_title.name, kind, api.price_label(detail), e)

    extra_streams = _fetch_extra_streams(kind, content_id, "movies", audio_langs, market, detail)

    path_components, filename = map_movie_path(select_title.name, getattr(select_title, "year", None))
    output_path = os.path.join(movie_folder(*path_components), f"{filename}.{extension_output}")
    return _download_multi_audio(stream, output_path, [primary_audio, *[c for c, _ in extra_streams]], extra_streams)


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

    # Get audio languages - use requested languages from GUI/options, falling back to scraper's stored languages
    detail = None
    try:
        # Try to get episode detail for audio languages (may fail, fallback to show-level)
        detail = api.get_tvshow_detail(scrape_serie.show_id, market)
    except Exception:
        detail = None

    stored_offered = getattr(scrape_serie, "audio_languages", None) or None
    audio_langs = _requested_audio_languages(detail, market, offered=stored_offered)
    primary_audio = audio_langs[0] if audio_langs else (getattr(scrape_serie, "audio", None) or api.audio_language(market))

    try:
        opts = _options()
        args = (
            obj_episode.id,
            "episodes",
            primary_audio,
            (opts.get("quality") or "FHD").upper(),
            (opts.get("device") or "lgui40").lower(),
        )
        stream = _request_stream(kind, args, market, detail)
    except Exception as e:
        return _stream_failure(obj_episode.name, kind, "", e)

    extra_streams = _fetch_extra_streams(kind, obj_episode.id, "episodes", audio_langs, market, detail)

    return _download_multi_audio(stream, output_path, [primary_audio, *[c for c, _ in extra_streams]], extra_streams)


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
        return _dash_download(url, stream.get("license_url"), api.streaming_uuid(stream), output_path, [])
    return HLS_Downloader(m3u8_url=url, output_path=output_path).start()
