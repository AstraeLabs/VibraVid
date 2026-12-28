# 06.06.25

import concurrent.futures
import contextlib
import inspect
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.http.request import validate_host
from django.shortcuts import redirect
from django.utils import timezone
from searchapp.api import get_api, get_available_sites, get_site_categories
from searchapp.api.base import Entries

from VibraVid.cli.command.equivalent_command import equivalent_command_builder
from VibraVid.core.run_plan import RunPlan
from VibraVid.core.ui.manual_tracks import manual_track_broker
from VibraVid.core.ui.outcome import FILE_EXISTS, DownloadOutcome, collect_outcome
from VibraVid.core.ui.pair_codes import BrokerSink, bind_pair_sink
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.core.utils.audio_selection import (
    audio_filter_for_selection,
    audio_language_context,
    filter_series_audio,
    normalize_audio_language,
)
from VibraVid.restream import base_url, setup_problem
from VibraVid.services._base.site_extra_args import (
    get_site_extra_args_schema as get_site_extra_args_schema,
)
from VibraVid.services._base.site_extra_args import (
    get_site_login_status as get_site_login_status,
)
from VibraVid.services._base.site_extra_args import (
    parse_site_extra_args as parse_site_extra_args,
)
from VibraVid.services._base.site_extra_args import (
    resolve_persisted_site_options as _resolve_persisted_site_options,
)

from .._download_infra import (
    _acquire_download_slot,
    _add_scheduled_download,
    _is_scheduled_cancelled,
    _release_download_slot,
    _remove_scheduled_download,
    _submit_download_task,
)
from ..library_index import forget
from ..models import WatchlistItem

logger = logging.getLogger(__name__)


_recent_webhooks = {}
_recent_webhooks_lock = threading.Lock()
_WEBHOOK_DEDUP_WINDOW = 300
_GLOBAL_SEARCH_TIMEOUT = 45
NOTHING_DOWNLOADED = "Nothing was downloaded: see the Logs page"
_MEDIA_KINDS = {
    'film': 'movie', 'movie': 'movie', 'ova': 'movie',
    'tv': 'series', 'serie': 'series', 'series': 'series', 'show': 'series',
    'ona': 'series', 'tv short': 'series', 'special': 'series',
    'song': 'song', 'track': 'song', 'music': 'song', 'podcast_episode': 'song',
    'album': 'album',
    'playlist': 'playlist',
    'podcast': 'podcast',
    'book': 'book', 'ebook': 'book', 'audiobook': 'book',
    'live': 'live',
}
_DIRECT_KINDS = {'movie', 'song', 'book'}
_FILTER_GROUPS = {'album': 'song', 'playlist': 'song', 'podcast': 'song'}
_update_check_cache: dict = {}
_UPDATE_CHECK_TTL = 3600
__all__ = ['_recent_webhooks', '_recent_webhooks_lock', '_WEBHOOK_DEDUP_WINDOW', '_GLOBAL_SEARCH_TIMEOUT', '_is_recent_webhook', '_mark_native_webhook_seen', '_MEDIA_KINDS', '_DIRECT_KINDS', '_FILTER_GROUPS', '_is_anime_source', '_media_item_to_display_dict', '_accepts_audio_format', '_to_bool', '_resolve_global_sites', '_run_global_search', '_log_gui_equivalent_command', '_run_download_in_thread', '_strm_problem', '_handle_series_download', '_tag_anime_entries', '_update_single_item', '_conf_dir', '_update_check_cache', '_UPDATE_CHECK_TTL']


def _mark_task_failed(download_id: str, title: str, site: str, media_type: str, error: str) -> None:
    """Write the terminal 'failed' state for a GUI download task."""
    try:
        _remove_scheduled_download(download_id)
        already_in_history = any(
            item.get("id") == download_id for item in download_tracker.get_history()
        )

        if download_id not in download_tracker.downloads and not already_in_history:
            download_tracker.start_download(download_id, title, site, media_type)

        if not already_in_history:
            download_tracker.complete_download(download_id, success=False, error=error)
    except Exception as tracker_err:
        logger.exception(f"[_task] Failed to update download tracker: {tracker_err}")


def _is_recent_webhook(tmdb_id, source=None, window_seconds=None, touch=True):
    """Return True if (source, tmdb_id) was processed in the last window_seconds."""
    if not tmdb_id:
        return False
    if window_seconds is None:
        window_seconds = _WEBHOOK_DEDUP_WINDOW
    now = time.time()
    key = (source, str(tmdb_id))
    with _recent_webhooks_lock:
        last_time = _recent_webhooks.get(key)
        if last_time and (now - last_time) < window_seconds:
            return True
        if touch:
            _recent_webhooks[key] = now
        # Clean old entries
        old_keys = [k for k, v in _recent_webhooks.items() if now - v > window_seconds]
        for k in old_keys:
            del _recent_webhooks[k]
        return False


def _mark_native_webhook_seen(tmdb_id, source: str):
    if not tmdb_id:
        return
    _is_recent_webhook(tmdb_id, source=source, window_seconds=_WEBHOOK_DEDUP_WINDOW, touch=True)


def _known_series_tmdb_id(raw: Any) -> int | None:
    """Return a valid integer TMDB id from an item_payload value, or None."""
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_anime_source(source_alias: str) -> bool:
    """True when the service is an anime one."""
    try:
        return str(get_site_categories().get(source_alias, "")).strip().lower() == 'anime'
    except Exception:
        return False


def _media_item_to_display_dict(item: Entries, source_alias: str) -> dict[str, Any]:
    """Convert Entries to template-friendly dictionary."""
    poster_url = item.poster if item.poster else "https://via.placeholder.com/300x450?text=Search"

    raw_type = str(item.type or "").strip().lower()
    media_kind = _MEDIA_KINDS.get(raw_type, 'movie' if item.is_movie else 'series')
    is_direct = media_kind in _DIRECT_KINDS

    filter_group = 'anime' if _is_anime_source(source_alias) else _FILTER_GROUPS.get(media_kind, media_kind)

    result = {
        'display_title': item.name,
        'display_type': item.type.capitalize(),
        'source': source_alias.capitalize(),
        'source_alias': source_alias,
        'bg_image_url': poster_url,
        'media_kind': media_kind,
        'filter_group': filter_group,
        'is_movie': is_direct,
        'year': item.year,
        'slug': item.slug,
        'tmdb_id': item.tmdb_id,
        'availability': item.desc,
        'catalog_language': ", ".join(item.catalog_languages or ([item.provider_language] if item.provider_language else [])),
        'catalog_languages': ",".join(item.catalog_languages or ([item.provider_language] if item.provider_language else [])),
    }

    # Ensure payload reflects the GUI behaviour (so start_download treats songs like single-item downloads)
    result['payload_json'] = json.dumps({**item.__dict__, 'is_movie': is_direct})
    return result


def _accepts_audio_format(func) -> bool:
    """True when *func* declares audio_format (or a **kwargs catch-all)."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return 'audio_format' in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _resolve_global_sites(site_token: str) -> list[str] | None:
    """Map a special dropdown token to a list of sites."""
    if site_token == "__all__":
        return get_available_sites()
    if site_token.startswith("__cat__:"):
        category = site_token.split(":", 1)[1]
        return [s for s, c in get_site_categories().items() if c == category]
    return None


def _run_global_search(query: str, sites: list[str], group_anime: bool = False):
    """Search `query` across many sites in parallel; `group_anime` merges the titles of one anime show (GUI only)."""
    results: list[dict[str, Any]] = []
    failed: list[str] = []
    if not sites:
        return results, failed

    def _one(site: str):
        api = get_api(site)
        found = api.search(query)
        if group_anime:
            found = api.group_search_results(found)
        items = [_media_item_to_display_dict(item, site) for item in found]
        return items, getattr(api, "search_warnings", [])

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(len(sites), 8))
    future_map = {executor.submit(_one, s): s for s in sites}
    try:
        for fut in concurrent.futures.as_completed(future_map, timeout=_GLOBAL_SEARCH_TIMEOUT):
            site = future_map[fut]
            try:
                items, warnings = fut.result()
                results.extend(items)
                if warnings:
                    failed.append(f"{site}: {'; '.join(warnings)}")
            except Exception as e:
                logger.warning(f"[global_search] '{site}' failed: {e}")
                failed.append(site)

    except concurrent.futures.TimeoutError:
        for fut, site in future_map.items():
            if not fut.done():
                logger.warning(f"[global_search] '{site}' timed out after {_GLOBAL_SEARCH_TIMEOUT}s")
                failed.append(site)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    results.sort(key=lambda r: (str(r.get("display_title") or "").lower(), r.get("source_alias") or ""))
    return results, failed


def _log_gui_equivalent_command(site: str, item_payload: dict[str, Any], season: str = None, episodes: str = None) -> None:
    """Log the CLI command equivalent to a GUI download."""
    try:
        equivalent_command_builder.log_equivalent_command_from_params(site=site, search=item_payload.get("name"), season=season, episode=episodes)
    except Exception:
        pass


def _strm_options(site: str, item_payload: dict[str, Any], season: str | None, quality: str | None, audio_filter: str | None) -> dict[str, Any]:
    """Run options that add the title to Jellyfin as a ``.strm`` instead of downloading it (see ``VibraVid.restream``)."""
    source = {"site": site, "payload": item_payload, "season": season, "quality": quality, "audio_filter": audio_filter}
    return {"strm": source, "exact_episode": True}


def _strm_problem(item_payload: dict[str, Any]) -> str | None:
    """Why this title cannot be added to Jellyfin, or None."""
    kind = _MEDIA_KINDS.get(str(item_payload.get("type") or "").strip().lower(), "movie" if item_payload.get("is_movie") else "series")
    if kind not in ("movie", "series"):
        return "Only films and series can be added to Jellyfin."
    problem = setup_problem()
    host = urlsplit(base_url()).hostname
    if not problem and not validate_host(host, settings.ALLOWED_HOSTS):
        problem = f"VibraVid refuses requests for {host}: add it to the ALLOWED_HOSTS variable and restart."
    return problem


def _record_skipped(outcome: DownloadOutcome, download_id: str, title: str, site: str, media_type: str) -> None:
    """One history entry for the files this job did not need to download, however many episodes they are."""
    for reason, paths in outcome.skipped_by_reason().items():
        single = len(paths) == 1
        text = f"{len(paths)} files already exist" if reason == FILE_EXISTS and not single else reason
        download_tracker.record_skipped(download_id, title, site, media_type, text, path=paths[0] if single else None)


def _run_download_in_thread(
    site: str, item_payload: dict[str, Any], season: str = None, episodes: str = None,
    media_type: str = "Film", output_path: str = None, audio_format: str = None,
    poster: str = None, _submit: bool = True, _metadata: list | None = None,
    _batch_id: str | None = None, quality: str | None = None,
    manual_tracks: bool = False, audio_language: str | None = None,
    strict_audio: bool = False, strm: bool = False, tell_skipped: bool = True,
    preselected_tracks: tuple[list, list] | None = None,
) -> concurrent.futures.Future | Callable[[], bool]:
    """Register a job, then submit it or return its worker for a sequential batch.

    ``tell_skipped=False`` is for the automatic checks (Watchlist, Sonarr/Radarr): they find the same file again at every round.
    """
    from VibraVid.core.utils.quality import normalize_quality
    quality = normalize_quality(quality) or None
    audio_language = audio_language or item_payload.get("_audio_language")

    if strict_audio and not audio_language and get_api(site).supports_audio_selection:
        audio_language = "auto"
    
    audio_language = normalize_audio_language(audio_language)
    audio_filter = audio_filter_for_selection(audio_language)
    
    if quality and not get_api(site).supports_quality_discovery:
        logger.warning(f"{site} cannot honor a chosen quality; ignoring {quality}")
        quality = None
    
    name = item_payload.get('name', 'Unknown')
    if season and episodes:
        title = f"{name} - S{season} E{episodes}"
    elif season:
        title = f"{name} - S{season}"
    else:
        title = name

    poster = poster or item_payload.get('poster')
    download_id = f"{site}_{uuid.uuid4().hex}"
    if preselected_tracks:
        tracks_meta, selected_indices = preselected_tracks
        if manual_track_broker.preselect(download_id, tracks_meta, selected_indices):
            manual_tracks = True
    run_plan = RunPlan.from_mapping({
        "audio_filter": audio_filter,
        "strict_audio": bool(strict_audio),
        "video_quality": None if manual_tracks else quality,
        "manual_tracks": bool(manual_tracks),
        **(_strm_options(site, item_payload, season, quality, audio_filter) if strm else {}),
    })
    planned_episodes = None
    if season and str(season).isdigit() and episodes:
        try:
            metadata = _metadata
            if metadata is None:
                api = get_api(site)
                media_item = Entries(**{k: v for k, v in item_payload.items() if k in Entries.__dataclass_fields__})
                with audio_language_context(audio_language):
                    metadata = api.get_series_metadata(media_item) or []
            
            metadata = filter_series_audio(metadata, audio_language)
            position = int(season)
            selected = next((s for s in metadata if str(s.number) == str(season)), None)
            if selected is None and not audio_language and 1 <= position <= len(metadata):
                selected = metadata[position - 1]
            available = {int(ep.number) for ep in selected.episodes} if selected else set()
            if available:
                planned = set()
                for part in str(episodes).split(","):
                    part = part.strip()
                    if part == "*":
                        planned.update(available)
                    elif "-" in part:
                        first, last = part.split("-", 1)
                        planned.update(range(int(first), int(last) + 1 if last.isdigit() else max(available) + 1))
                    else:
                        planned.add(int(part))
                planned_episodes = sorted(planned & available)
                if audio_language and planned_episodes:
                    episodes = ",".join(map(str, planned_episodes))
        except Exception:
            logger.warning(f"Could not expand queued episodes for {title}", exc_info=True)
    stop_scope = "download"
    if str(media_type).lower() in {"serie", "tv", "series", "anime"}:
        stop_scope = "episode" if str(episodes or "").strip().isdigit() else "season"
    if _batch_id:
        stop_scope = "seasons"
    _add_scheduled_download(download_id, title, site, media_type, season, episodes,
                            poster=poster, planned_episodes=planned_episodes,
                            stop_scope=stop_scope, batch_id=_batch_id)

    def _task():
        if _is_scheduled_cancelled(download_id):
            _remove_scheduled_download(download_id)
            download_tracker.clear_stop_request(download_id)
            return False
        _acquire_download_slot()
        slot_held = True
        plan_scope = contextlib.ExitStack()

        def _release_slot_for_manual_choice():
            nonlocal slot_held
            if slot_held:
                _release_download_slot()
                slot_held = False

        def _acquire_slot_after_manual_choice():
            nonlocal slot_held
            if not slot_held:
                _acquire_download_slot()
                slot_held = True

        try:
            if _is_scheduled_cancelled(download_id):
                logger.info("[_task] Download cancelled before start")
                _remove_scheduled_download(download_id)
                return False

            # Set context for downloaders in this thread
            plan_scope.enter_context(run_plan.check().apply())
            outcome = plan_scope.enter_context(collect_outcome())

            # A service that pairs a TV device mid-download (e.g. an expired Prime Video token) shows its code on the Downloads page
            plan_scope.enter_context(bind_pair_sink(BrokerSink(
                download_id, title, is_cancelled=lambda: _is_scheduled_cancelled(download_id) or download_tracker.is_stopped(download_id),
            )))
            
            context_tracker.defer_manual_tracks = False
            context_tracker.manual_track_on_wait = _release_slot_for_manual_choice if manual_tracks else None
            context_tracker.manual_track_on_confirm = _acquire_slot_after_manual_choice if manual_tracks else None
            context_tracker.download_id = download_id
            context_tracker.site_name = site
            context_tracker.media_type = media_type
            context_tracker.fallback_poster_url = poster
            context_tracker.series_tmdb_id = _known_series_tmdb_id(item_payload.get("tmdb_id"))
            context_tracker.metadata_provider = None
            context_tracker.metadata_id = None
            context_tracker.is_gui = True
            context_tracker.is_cancelled_callback = _is_scheduled_cancelled
            context_tracker.season = int(season) if str(season or "").isdigit() else 0
            context_tracker.episode = int(episodes) if str(episodes or "").isdigit() else 0
            context_tracker.site_options = _resolve_persisted_site_options(site)
            context_tracker.local.download_ok_count = 0

            api = get_api(site)

            # Create Entries from payload
            entries_fields = {k: v for k, v in item_payload.items() if k in Entries.__dataclass_fields__}
            media_item = Entries(**entries_fields)
            context_tracker.metadata_title = media_item

            # audio_format override for providers that support it (e.g. Spotify)
            if audio_format:
                media_item.audio_format = audio_format

            # output_path stored in context so downstream helpers can read it
            if output_path:
                context_tracker.output_path = output_path

            if not strm:  # the CLI has no equivalent of "Add to Jellyfin"
                _log_gui_equivalent_command(site, item_payload, season, episodes)
            logger.debug(f"[_task] Calling api.start_download with: season={season}, episodes={episodes}, output_path={output_path}, audio_format={audio_format}")
            if audio_format and _accepts_audio_format(api.start_download):
                provider_result = api.start_download(
                    media_item,
                    season=season,
                    episodes=episodes,
                    audio_format=audio_format,
                )
            else:
                provider_result = api.start_download(
                    media_item,
                    season=season,
                    episodes=episodes,
                )

            if _is_scheduled_cancelled(download_id):
                # Keep the cancellation marker until the provider's episode loop exits.
                download_tracker.complete_download(download_id, success=False, error="cancelled")
                return False

            if provider_result is False:
                raise RuntimeError(f"{site} reported that the download did not complete successfully")

            final_state = next(
                (item for item in download_tracker.get_history() if item.get("id") == download_id),
                None,
            )
            if final_state and final_state.get("status") in {"failed", "cancelled", "timed_out"}:
                error_msg = final_state.get("error") or final_state.get("status") or "download_failed"
                raise RuntimeError(error_msg)

            # A provider returning without an error is not proof of a download.
            # Local files are handled by the watchlist before scheduling a job.
            if final_state is None and context_tracker.download_ok_count > 0:
                if download_id not in download_tracker.downloads:
                    download_tracker.start_download(download_id, title, site, media_type)
                download_tracker.complete_download(download_id, success=True)
                final_state = next(
                    (item for item in download_tracker.get_history() if item.get("id") == download_id),
                    None,
                )
            completed = bool(final_state and final_state.get("status") == "completed")
            if tell_skipped:
                _record_skipped(outcome, download_id, title, site, media_type)
                if final_state is None and not outcome.skipped:  # e.g. the season has no episodes: the service only prints it
                    _mark_task_failed(download_id, title, site, media_type, outcome.failures[-1] if outcome.failures else NOTHING_DOWNLOADED)
            if completed:
                forget(name)
                return True
            return False
        except Exception as e:
            error_msg = str(e) or "Unknown error"
            logger.exception(f"[_task] Download task failed: {error_msg}")
            _mark_task_failed(download_id, title, site, media_type, error_msg)
            raise
        finally:
            _remove_scheduled_download(download_id)
            download_tracker.clear_stop_request(download_id)
            download_tracker.discard(download_id)  # normally closed already: this only drops an entry nobody closed
            plan_scope.close()  # restores audio_filter / video_quality / manual_tracks
            context_tracker.defer_manual_tracks = False
            context_tracker.manual_track_on_wait = None
            context_tracker.manual_track_on_confirm = None
            manual_track_broker.forget(download_id)
            context_tracker.is_gui = False
            context_tracker.download_id = None
            context_tracker.poster_url = None
            context_tracker.output_path = None
            context_tracker.season = 0
            context_tracker.episode = 0
            context_tracker.episode_name = None
            context_tracker.series_tmdb_id = None
            context_tracker.is_cancelled_callback = None
            context_tracker.site_options = None
            if slot_held:
                _release_download_slot()

    return _submit_download_task(_task) if _submit else _task


def _handle_series_download(request: HttpRequest) -> HttpResponse:
    """Handle POST downloads from series_detail: full series, full season, or selected episodes."""
    source_alias = request.POST.get("source_alias")
    item_payload_raw = request.POST.get("item_payload")
    download_type = request.POST.get("download_type")
    season_number = request.POST.get("season_number")
    selected_episodes = request.POST.get("selected_episodes", "")
    manual_tracks = request.POST.get("manual_tracks") == "on"
    track_options = {"manual_tracks": True} if manual_tracks else {}
    from VibraVid.core.utils.quality import normalize_quality
    try:
        quality = normalize_quality(request.POST.get("quality")) or None
        audio_language = normalize_audio_language(request.POST.get("audio_language"))
        if audio_language:
            track_options["audio_language"] = audio_language
    except ValueError:
        messages.error(request, "Invalid quality or audio language selection.")
        return redirect("search_home")

    if not all([source_alias, item_payload_raw]):
        messages.error(request, "Missing base parameters for the download.")
        return redirect("search_home")

    try:
        item_payload = json.loads(item_payload_raw)
        audio_language = normalize_audio_language(request.POST.get("audio_language") or item_payload.get("_audio_language"))
        if audio_language:
            track_options["audio_language"] = audio_language
    except (ValueError, TypeError):
        messages.error(request, "Error parsing the data.")
        return redirect("search_home")

    if request.POST.get("strm") == "on":
        problem = _strm_problem(item_payload)
        if problem:
            messages.error(request, problem)
            return redirect("search_home")
        track_options["strm"] = True

    media_type = (item_payload.get("type") or "tv").lower()

    if download_type in {"full_series", "selected_seasons"}:
        if download_type == "full_series":
            try:
                api = get_api(source_alias)
                media_item = Entries(**{k: v for k, v in item_payload.items() if k in Entries.__dataclass_fields__})
                with audio_language_context(audio_language):
                    metadata = filter_series_audio(api.get_series_metadata(media_item) or [], audio_language)
                seasons = [str(s.number) for s in metadata]
            except Exception:
                logger.exception("Could not plan full series download")
                messages.error(request, "Unable to load seasons for this series.")
                return redirect("search_home")
        else:
            metadata = None
            seasons = list(dict.fromkeys(s.strip() for s in request.POST.get("selected_seasons", "").split(",") if s.strip()))
        if not seasons:
            messages.error(request, "No season selected.")
            return redirect("search_home")
        if metadata is None:
            try:
                api = get_api(source_alias)
                media_item = Entries(**{k: v for k, v in item_payload.items() if k in Entries.__dataclass_fields__})
                with audio_language_context(audio_language):
                    metadata = filter_series_audio(api.get_series_metadata(media_item) or [], audio_language)
            except Exception:
                logger.warning("Could not expand selected seasons", exc_info=True)
                metadata = []
        if audio_language:
            eligible_seasons = {str(s.number) for s in metadata}
            seasons = [s for s in seasons if s in eligible_seasons]
            if not seasons:
                messages.warning(request, "No episodes are available in the selected audio language.")
                return redirect("search_home")
        # Register every season before submitting the sequential worker so jobs
        # waiting for executor capacity are already visible and cancellable.
        batch_id = uuid.uuid4().hex if len(seasons) > 1 else None
        tasks = [_run_download_in_thread(source_alias, item_payload, season=s,
                                        episodes="*", media_type=media_type, _submit=False, _metadata=metadata, _batch_id=batch_id, quality=quality, **track_options)
                 for s in seasons]

        def _download_seasons():
            for task in tasks:
                try:
                    task()
                except Exception:
                    logger.exception("Season download failed")

        _submit_download_task(_download_seasons)
        return redirect("download_dashboard")

    elif download_type == "full_season":
        if not season_number:
            messages.error(request, "Missing season number.")
            return redirect("search_home")
        _run_download_in_thread(source_alias, item_payload, season=season_number,
                                episodes="*", media_type=media_type, quality=quality, **track_options)
        return redirect("download_dashboard")

    else:
        if not season_number:
            messages.error(request, "Missing season number.")
            return redirect("search_home")

        episode_param = selected_episodes.strip() if selected_episodes else None
        logger.debug(f"episode_param after strip: '{episode_param}'")

        if not episode_param:
            logger.error("episode_param is empty/None!")
            messages.error(request, "No episode selected.")
            from django.urls import reverse
            url = reverse('series_detail') + f"?source_alias={source_alias}&item_payload={item_payload_raw}"
            return redirect(url)

        logger.debug(f"Proceeding with episodes: {episode_param}")
        _run_download_in_thread(
            site=source_alias,
            item_payload=item_payload,
            season=season_number,
            episodes=episode_param,
            media_type=media_type, quality=quality, **track_options,
        )
        logger.debug(f"Download thread started for S{season_number} E{episode_param}")

        return redirect("download_dashboard")


def _tag_anime_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flag downloads coming from an anime service, for display only."""
    for entry in entries:
        try:
            if _is_anime_source(str(entry.get("site") or "").strip().lower()):
                entry["is_anime"] = True
        except Exception:
            continue
    return entries


def _update_single_item(item: WatchlistItem) -> bool:
    """Internal helper to update a single watchlist item."""
    try:
        if item.is_movie:
            item.last_checked_at = timezone.now()
            item.has_new_seasons = False
            item.has_new_episodes = False
            item.save(update_fields=["last_checked_at", "has_new_seasons", "has_new_episodes"])
            return False

        api = get_api(item.source_alias)
        item_payload = json.loads(item.item_payload)
        entries_fields = {k: v for k, v in item_payload.items() if k in Entries.__dataclass_fields__}
        media_item = Entries(**entries_fields)

        if media_item.is_movie:
            item.is_movie = True
            item.last_checked_at = timezone.now()
            item.has_new_seasons = False
            item.has_new_episodes = False
            item.save(update_fields=["is_movie", "last_checked_at", "has_new_seasons", "has_new_episodes"])
            return False

        seasons = api.get_series_metadata(media_item)

        if not seasons:
            return False

        current_num_seasons = len(seasons)
        last_season = seasons[-1]
        current_last_season_episodes = last_season.episode_count

        changed = False

        # If item has 0 seasons (first add), just set the initial values without marking as "new"
        if item.num_seasons == 0:
            item.num_seasons = current_num_seasons
            item.last_season_episodes = current_last_season_episodes
            changed = True
        else:
            if current_num_seasons > item.num_seasons:
                item.has_new_seasons = True
                item.num_seasons = current_num_seasons
                changed = True

            if current_last_season_episodes > item.last_season_episodes:
                item.has_new_episodes = True
                item.last_season_episodes = current_last_season_episodes
                changed = True

        item.last_checked_at = timezone.now()
        item.save(update_fields=["num_seasons", "last_season_episodes", "has_new_seasons",
                                 "has_new_episodes", "last_checked_at"])
        return changed
    except Exception as e:
        logger.exception(f"Error updating {item.name}: {e}")
        return False


def _conf_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "Conf")
