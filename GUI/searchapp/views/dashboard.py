# 06.06.25

import json
import logging
import math
from datetime import datetime, timezone

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from VibraVid.core.ui.manual_tracks import TrackSelectionError, manual_track_broker
from VibraVid.core.ui.pair_codes import pair_code_broker
from VibraVid.core.ui.tracker import download_tracker

from .._download_infra import (
    _cancel_scheduled_download,
    _clear_queued_downloads,
    _enrich_active_downloads_with_series,
    _extract_series_base_title,
    _get_scheduled_downloads,
    _remove_queued_download,
    _same_series,
    cancelled_scheduled_downloads,
    scheduled_downloads,
    scheduled_downloads_lock,
)
from ..models import NotificationMark
from ._shared import _tag_anime_entries

logger = logging.getLogger(__name__)
NOTICE_STATUSES = frozenset({"completed", "failed", "timed_out", "skipped"})  # cancelled ones were stopped by the user: nothing to tell
NOTICE_LIMIT = 15
NOTICE_ERROR_CHARS = 160
NOTICE_MARK_ID = 1
STRM_EXTENSION = ".strm"  # a title added to Jellyfin: its history entry points to the .strm, not to a video
__all__ = [
    'get_downloads_json',
    'confirm_manual_tracks',
    'get_downloads_summary',
    'kill_download',
    'remove_queued_download',
    'clear_queued_downloads',
    'kill_and_clear_queue',
    'clear_download_history',
    'stop_all_downloads',
    'download_notifications',
    'download_notifications_seen',
    'download_notifications_clear',
]


def get_downloads_json(request: HttpRequest) -> JsonResponse:
    """API endpoint to get real-time download progress."""
    active_downloads = _enrich_active_downloads_with_series(download_tracker.get_active_downloads())
    history = download_tracker.get_history()
    active_ids = {d.get("id") for d in active_downloads if d.get("id")}
    scheduled = _get_scheduled_downloads(exclude_ids=active_ids)

    try:
        wanted = int(request.GET.get("history", ""))
    except (TypeError, ValueError):
        wanted = 0
    if wanted > 0:
        history = history[:wanted]

    return JsonResponse({
        "active": _tag_anime_entries(active_downloads),
        "scheduled": _tag_anime_entries(scheduled),
        "history": _tag_anime_entries(history),
        "pending_tracks": [
            {**req, "title": next(
                (item.get("title") for item in active_downloads if item.get("id") == req["download_id"]),
                req["download_id"],
            )} for req in manual_track_broker.list_pending()
        ],
        "pending_pairs": [
            {**pair, "download_id": pair["key"], "title": pair.get("label") or pair["key"]}
            for pair in pair_code_broker.list_pending()
        ],
    })


@require_POST
def confirm_manual_tracks(request: HttpRequest) -> JsonResponse:
    """Confirm exact stream indices for one pending GUI download."""
    try:
        payload = json.loads(request.body)
        manual_track_broker.submit(
            payload.get("download_id"), payload.get("token"), payload.get("selected")
        )
    except (TypeError, ValueError, json.JSONDecodeError, AttributeError, TrackSelectionError) as exc:
        return JsonResponse({"status": "error", "message": str(exc)}, status=400)
    return JsonResponse({"status": "success"})


def get_downloads_summary(request: HttpRequest) -> JsonResponse:
    """API endpoint exposing a compact, read-only summary of the download queue
    (counts + current item), meant for external dashboards (e.g. Homepage)."""
    active_downloads = _enrich_active_downloads_with_series(download_tracker.get_active_downloads())
    history = download_tracker.get_history()
    active_ids = {d.get("id") for d in active_downloads if d.get("id")}
    scheduled = _get_scheduled_downloads(exclude_ids=active_ids)

    current = None
    if active_downloads:
        top = active_downloads[0]
        current = {
            "id": top.get("id"),
            "title": top.get("title"),
            "site": top.get("site"),
            "status": top.get("status"),
            "progress": top.get("progress"),
            "speed": top.get("speed"),
            "size": top.get("size"),
        }

    return JsonResponse({
        "active": len(active_downloads),
        "queued": len(scheduled),
        "history": len(history),
        "current": current,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


def _finished_downloads() -> list[dict]:
    """Finished downloads worth a notice, newest first."""
    finished = [item for item in download_tracker.get_history() if item.get("status") in NOTICE_STATUSES and item.get("end_time")]
    return sorted(finished, key=lambda item: float(item["end_time"]), reverse=True)


def _notice_mark(finished: list[dict]) -> NotificationMark:
    """The shared mark; the first time, everything already in the history counts as seen."""
    newest = float(finished[0]["end_time"]) if finished else 0.0
    mark, _created = NotificationMark.objects.get_or_create(pk=NOTICE_MARK_ID, defaults={"seen_until": newest})
    return mark


def _notice(item: dict, seen_until: float) -> dict:
    error = str(item.get("error") or "")
    return {
        "id": item.get("id"),
        "title": item.get("title") or "",
        "season": item.get("season"),
        "episode": item.get("episode"),
        "site": item.get("site") or "",
        "status": item["status"] if item["status"] in ("completed", "skipped") else "failed",
        "jellyfin": bool(item.get("jellyfin")) or str(item.get("path") or "").lower().endswith(STRM_EXTENSION),
        "end_time": float(item["end_time"]),
        "error": error if len(error) <= NOTICE_ERROR_CHARS else error[:NOTICE_ERROR_CHARS - 1] + "…",
        "seen": float(item["end_time"]) <= seen_until,
    }


@require_GET
def download_notifications(request: HttpRequest) -> JsonResponse:
    """The bell: the last finished downloads and how many of them nobody has seen yet, on any device."""
    finished = _finished_downloads()
    mark = _notice_mark(finished)
    visible = [item for item in finished if float(item["end_time"]) > mark.cleared_until]
    seen_until = max(mark.seen_until, mark.cleared_until)
    return JsonResponse({
        "unseen": sum(1 for item in visible if float(item["end_time"]) > seen_until),
        "items": [_notice(item, seen_until) for item in visible[:NOTICE_LIMIT]],
    })


@require_POST
def download_notifications_seen(request: HttpRequest) -> JsonResponse:
    """{"until": end_time}: everything finished up to there was seen. The mark only moves forward, and never past the newest download."""
    try:
        until = float(json.loads(request.body or b"{}").get("until"))
    except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
        return JsonResponse({"status": "error", "message": "'until' must be a number"}, status=400)
    if not math.isfinite(until):
        return JsonResponse({"status": "error", "message": "'until' must be a number"}, status=400)

    finished = _finished_downloads()
    mark = _notice_mark(finished)
    newest = float(finished[0]["end_time"]) if finished else 0.0
    until = min(until, newest)
    NotificationMark.objects.filter(pk=mark.pk, seen_until__lt=until).update(seen_until=until)
    effective = max(until, mark.seen_until, mark.cleared_until)
    return JsonResponse({"status": "success", "unseen": sum(1 for item in finished if float(item["end_time"]) > effective)})


@require_POST
def download_notifications_clear(request: HttpRequest) -> JsonResponse:
    """Hide all finished downloads up to the newest one from the bell, shared by every device."""
    finished = _finished_downloads()
    mark = _notice_mark(finished)
    newest = float(finished[0]["end_time"]) if finished else 0.0
    NotificationMark.objects.filter(pk=mark.pk, cleared_until__lt=newest).update(cleared_until=newest)
    NotificationMark.objects.filter(pk=mark.pk, seen_until__lt=newest).update(seen_until=newest)
    return JsonResponse({"status": "success", "unseen": 0, "items": []})


def kill_download(request: HttpRequest) -> JsonResponse:
    """API view to cancel a download."""
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            download_id = data.get("download_id")
            if download_id:
                with scheduled_downloads_lock:
                    batch_id = scheduled_downloads.get(download_id, {}).get("batch_id")
                    target_ids = {download_id}
                    if batch_id:
                        target_ids.update(
                            job_id for job_id, info in scheduled_downloads.items()
                            if info.get("batch_id") == batch_id
                        )
                    cancelled_scheduled_downloads.update(target_ids)
                    for job_id in target_ids:
                        scheduled_downloads.pop(job_id, None)
                for job_id in target_ids:
                    download_tracker.request_stop(job_id)
                return JsonResponse({"status": "success"})

        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=400)

    return JsonResponse({"status": "error", "message": "Method not allowed", "status_code": 405}, status=405)


def stop_all_downloads(request: HttpRequest) -> JsonResponse:
    """Cancel queued jobs before stopping their active episode."""
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Method not allowed"}, status=405)
    with scheduled_downloads_lock:
        cancelled_scheduled_downloads.update(scheduled_downloads)
        scheduled_downloads.clear()
    for item in download_tracker.get_active_downloads():
        _cancel_scheduled_download(item["id"])
        download_tracker.request_stop(item["id"])
    return JsonResponse({"status": "success"})


def remove_queued_download(request: HttpRequest) -> JsonResponse:
    """Remove one scheduled download without stopping active downloads."""
    if request.method != "POST":
        return JsonResponse(
            {"status": "error", "message": "Method not allowed"},
            status=405,
        )

    try:
        data = json.loads(request.body)
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=400)

    download_id = str(data.get("download_id") or "").strip()
    if not download_id:
        return JsonResponse(
            {"status": "error", "message": "download_id is required"},
            status=400,
        )

    active_ids = {
        item.get("id")
        for item in download_tracker.get_active_downloads()
        if item.get("id")
    }
    if download_id in active_ids:
        return JsonResponse(
            {"status": "error", "message": "Download has already started"},
            status=409,
        )

    if not _remove_queued_download(download_id, active_ids=active_ids):
        return JsonResponse(
            {"status": "error", "message": "Queued download not found"},
            status=404,
        )

    return JsonResponse({"status": "success", "download_id": download_id})


def clear_queued_downloads(request: HttpRequest) -> JsonResponse:
    """Remove every scheduled download that has not started."""
    if request.method != "POST":
        return JsonResponse(
            {"status": "error", "message": "Method not allowed"},
            status=405,
        )

    active_ids = {
        item.get("id")
        for item in download_tracker.get_active_downloads()
        if item.get("id")
    }
    removed_ids = _clear_queued_downloads(active_ids=active_ids)

    return JsonResponse(
        {
            "status": "success",
            "removed": len(removed_ids),
            "download_ids": removed_ids,
        }
    )


def kill_and_clear_queue(request: HttpRequest) -> JsonResponse:
    """API view to cancel a specific download and empty the entire scheduled queue."""
    if request.method == "POST":
        try:
            data = json.loads(request.body)

            # 1. Kill the active process if provided
            download_id = data.get("download_id")
            series_name = data.get("series_name")
            target_site = ""
            target_series = _extract_series_base_title(series_name)

            if download_id:
                # Resolve target site/title from current scheduled queue first.
                with scheduled_downloads_lock:
                    info = scheduled_downloads.get(download_id)
                if info:
                    target_site = str(info.get("site") or "").strip()
                    if not target_series:
                        target_series = _extract_series_base_title(info.get("title", ""))

                # Fallback to active downloads if needed.
                if not info:
                    active_items = download_tracker.get_active_downloads()
                    active_info = next((d for d in active_items if d.get("id") == download_id), None)
                    if active_info:
                        target_site = str(active_info.get("site") or "").strip()
                        if not target_series:
                            target_series = _extract_series_base_title(active_info.get("title", ""))

                _cancel_scheduled_download(download_id)
                download_tracker.request_stop(download_id)

            # 2. Stop other active downloads for the same series (same site + same series base).
            if target_series:
                active_to_stop = []
                for item in download_tracker.get_active_downloads():
                    current_id = item.get("id")
                    if not current_id:
                        continue
                    if target_site and str(item.get("site") or "").strip() != target_site:
                        continue
                    if _same_series(item.get("title", ""), target_series):
                        active_to_stop.append(current_id)

                for current_id in active_to_stop:
                    _cancel_scheduled_download(current_id)
                    download_tracker.request_stop(current_id)

            # 3. Clear queued items for the same series (same site + same series base).
            with scheduled_downloads_lock:
                to_remove = []
                for d_id, d_info in scheduled_downloads.items():
                    if not target_series:
                        continue
                    if target_site and str(d_info.get("site") or "").strip() != target_site:
                        continue
                    if _same_series(d_info.get("title", ""), target_series):
                        cancelled_scheduled_downloads.add(d_id)
                        to_remove.append(d_id)
                for d_id in to_remove:
                    scheduled_downloads.pop(d_id, None)

            return JsonResponse({"status": "success"})

        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=400)

    return JsonResponse({"status": "error", "message": "Method not allowed", "status_code": 405}, status=405)


def clear_download_history(request: HttpRequest) -> JsonResponse:
    """API view to clear the download history."""
    if request.method == "POST":
        try:
            download_tracker.clear_history()
            return JsonResponse({"status": "success"})
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=500)
    return JsonResponse({"status": "error", "message": "Method not allowed"}, status=405)
