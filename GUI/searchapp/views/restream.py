# 11.12.26

import logging
import re
from functools import wraps

from django.http import HttpRequest, HttpResponse, StreamingHttpResponse
from django.views.decorators.http import require_safe
from searchapp.api import get_api
from searchapp.api.base import Entries

from VibraVid.remote.models import RemoteError, ResolvedMedia
from VibraVid.remote.server import resolve_media
from VibraVid.restream import RestreamError, StreamItem, enabled
from VibraVid.restream.playlist import master_playlist, media_playlist
from VibraVid.restream.session import StreamSession, get_session, playback_plan

from ._shared import _resolve_persisted_site_options

logger = logging.getLogger(__name__)
__all__ = ['stream_master', 'stream_playlist', 'stream_init', 'stream_segment', 'stream_key', 'stream_file']

PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
CONTENT_TYPES = {
    "ts": "video/mp2t",
    "m4s": "video/mp4",
    "mp4": "video/mp4",
    "aac": "audio/aac",
    "ac3": "audio/ac3",
    "ec3": "audio/eac3",
    "mp3": "audio/mpeg",
    "bin": "application/octet-stream",
}
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _resolve(item: StreamItem) -> list[ResolvedMedia]:
    """Ask the service for the links of *item*, through its own download flow."""
    entry = Entries(**{k: v for k, v in item.payload.items() if k in Entries.__dataclass_fields__})
    options = _resolve_persisted_site_options(item.site)
    try:
        medias, _hooks = resolve_media(
            get_api(item.site), entry, item.site, item.payload, item.season, item.episode, options, plan=playback_plan(item)
        )
    except RemoteError as exc:
        raise RestreamError(exc.message) from exc
    return medias


def _player_route(view):
    """GET/HEAD only, off unless ``[RESTREAM] enabled``; a title that cannot be played answers with the reason as plain text."""

    @wraps(view)
    def wrapper(request: HttpRequest, item_id: str, **kwargs) -> HttpResponse:
        if not enabled():
            return HttpResponse("Streaming is off", status=404, content_type="text/plain")
        try:
            response = view(request, get_session(item_id, _resolve), **kwargs)
        except RestreamError as exc:
            logger.warning("[restream] %s: %s", request.path, exc.message)
            response = HttpResponse(exc.message, status=exc.status, content_type="text/plain; charset=utf-8")
        response["Access-Control-Allow-Origin"] = "*"  # browser players run on the address of Jellyfin
        response["Cache-Control"] = "no-store"
        return response

    return require_safe(wrapper)


@_player_route
def stream_master(request: HttpRequest, session: StreamSession) -> HttpResponse:
    return HttpResponse(master_playlist(session.source()), content_type=PLAYLIST_TYPE)


@_player_route
def stream_playlist(request: HttpRequest, session: StreamSession, track: str) -> HttpResponse:
    return HttpResponse(media_playlist(session.source().track(track)), content_type=PLAYLIST_TYPE)


@_player_route
def stream_init(request: HttpRequest, session: StreamSession, track: str) -> HttpResponse:
    return HttpResponse(session.segment(track, None), content_type=CONTENT_TYPES["mp4"])


@_player_route
def stream_segment(request: HttpRequest, session: StreamSession, track: str, index: int, extension: str) -> HttpResponse:
    return HttpResponse(session.segment(track, index), content_type=CONTENT_TYPES.get(extension, CONTENT_TYPES["bin"]))


@_player_route
def stream_key(request: HttpRequest, session: StreamSession, track: str, index: int) -> HttpResponse:
    return HttpResponse(session.key(track, index), content_type=CONTENT_TYPES["bin"])


def _asked_range(header: str, total: int) -> tuple[int, int] | None:
    """``(first, last)`` byte of a ``Range`` header on a file of *total* bytes; None when it cannot be satisfied."""
    match = _RANGE_RE.match(header.strip())
    if not match or not any(match.groups()):
        return 0, total - 1  # not a range we know: the whole file, as the standard says
    first, last = match.groups()
    if not first:  # bytes=-500: the last 500
        start, end = max(0, total - int(last)), total - 1
    else:
        start, end = int(first), min(int(last), total - 1) if last else total - 1
    return (start, end) if start <= end else None


@_player_route
def stream_file(request: HttpRequest, session: StreamSession) -> HttpResponse:
    asked = request.headers.get("Range", "")
    total = session.file_size()
    span = _asked_range(asked, total)

    if span is None:
        return HttpResponse(status=416, headers={"Content-Range": f"bytes */{total}"})
    start, end = span
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
    if asked:
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    status = 206 if asked else 200
    if request.method == "HEAD":
        return HttpResponse(status=status, content_type=CONTENT_TYPES["mp4"], headers=headers)
    return StreamingHttpResponse(session.file_blocks(start, end), status=status, content_type=CONTENT_TYPES["mp4"], headers=headers)
