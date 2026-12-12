# 11.12.26

import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterator

from VibraVid.core.run_plan import RunPlan
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.remote.factory import build_downloader
from VibraVid.remote.models import ResolvedMedia
from VibraVid.remote.server import _in_thread

from . import protection
from .items import RestreamError, StreamItem
from .tracks import Piece, Source, Track, collect_tracks, media_client

logger = logging.getLogger(__name__)

IDLE_SECONDS = 30 * 60  # a title nobody asks anything about is forgotten
RENEW_PAUSE = 30.0  # links asked again sooner than this would not be any better
FAILURE_PAUSE = 15.0  # players insist: a title that just failed answers from memory
EXPIRED = frozenset({401, 403, 404, 410})
ATTEMPTS = 3
KEY_BYTES = 16
HEAD_BYTES = 1024 * 1024
FIRST_BLOCK = 512 * 1024
MAX_BLOCK = 4 * 1024 * 1024

Resolver = Callable[[StreamItem], list[ResolvedMedia]]
_sessions: dict[str, "StreamSession"] = {}
_sessions_lock = threading.Lock()


def playback_plan(item: StreamItem) -> RunPlan:
    """The choices made when the title was added, for every time it is resolved again."""
    return RunPlan.from_mapping({"video_quality": item.quality, "audio_filter": item.audio_filter, "exact_episode": True})


def load_source(media: ResolvedMedia, item: StreamItem) -> Source:
    def work() -> Source:
        found: list = []
        context_tracker.site_name = item.site
        context_tracker.is_gui = True  # never an interactive choice of the tracks
        context_tracker.hide_manifest_info = True
        with tempfile.TemporaryDirectory(prefix="vibravid-stream-", ignore_cleanup_errors=True) as folder, playback_plan(item).apply():
            context_tracker.capture_streams = found
            downloader = build_downloader(media, os.path.join(folder, "stream.mkv"))
            downloader.download_id = None  # not a download: it must not show up in the list
            result = downloader.start()
            if not found:
                raise RestreamError(result.error or "The manifest of this title cannot be read")
            return collect_tracks(found[0], key=media.key)

    protection.check_key(media.key)
    if media.kind == "mp4":
        return direct_source(media.url, media.headers)
    return _in_thread(work)


def direct_source(url: str, headers: dict) -> Source:
    """A plain MP4: played as it is, as long as the server lets the player jump inside it."""
    source = Source(headers=dict(headers or {}), file=Piece(url=url))
    with media_client(source.headers) as client:
        response = client.get(url, headers={"Range": f"bytes=0-{HEAD_BYTES - 1}"})
    if response.status_code >= 400:
        raise RestreamError(f"The site answered {response.status_code} for this video", response.status_code)
    if response.status_code != 206:
        raise RestreamError("The server of this video does not allow jumping inside it: download it instead", 422)
    protection.check_bytes(response.content)
    return source


class StreamSession:
    """One title while it is being played."""

    def __init__(self, item: StreamItem, resolver: Resolver):
        self.item = item
        self.last_used = time.monotonic()
        self._resolver = resolver
        self._lock = threading.Lock()
        self._source: Source | None = None
        self._client = None
        self._resolved_at = 0.0
        self._failure: tuple[RestreamError, float] | None = None
        self._keys: dict[str, bytes] = {}
        self._file_size = 0

    def source(self) -> Source:
        """The links of the title; the first request asks the service, the ones arriving meanwhile wait for it."""
        with self._lock:
            return self._source or self._resolve()

    def _resolve(self) -> Source:
        if self._failure and time.monotonic() - self._failure[1] < FAILURE_PAUSE:
            raise self._failure[0]
        try:
            medias = self._resolver(self.item)
            if len(medias) > 1:
                logger.info(f"restream: {self.item.site} answered {len(medias)} videos for {self.item.title!r}, playing the first one")
            source = load_source(medias[0], self.item)
        except RestreamError as exc:
            self._failure = (exc, time.monotonic())
            raise
        except Exception as exc:
            logger.warning(f"restream: cannot resolve {self.item.title!r} on {self.item.site}: {exc}", exc_info=True)
            failure = RestreamError(f"{self.item.site}: {exc}")
            self._failure = (failure, time.monotonic())
            raise failure from exc

        self._failure = None
        self._client = media_client(source.headers)
        self._resolved_at = time.monotonic()
        self._source = source
        self._keys.clear()
        return source

    def _renew(self, stale: Source) -> Source:
        """Fresh links after *stale* expired; the same ones when they were just asked for, or when another request already renewed them."""
        with self._lock:
            if self._source is stale and time.monotonic() - self._resolved_at >= RENEW_PAUSE:
                logger.info(f"restream: the links of {self.item.title!r} expired, asking {self.item.site} again")
                return self._resolve()
            return self._source or stale

    def _fetch(self, pick: Callable[[Source], Piece], headers: dict | None = None):
        """GET what *pick* finds in the title, once more with fresh links when the site refuses the old ones."""
        self.last_used = time.monotonic()
        source = self.source()
        response = self._get(pick(source), headers)
        if response.status_code in EXPIRED:
            fresh = self._renew(source)
            if fresh is not source:
                response = self._get(pick(fresh), headers)
        if response.status_code >= 400:
            raise RestreamError(f"{self.item.site} answered {response.status_code}", response.status_code)
        return response

    def _get(self, piece: Piece, headers: dict | None):
        client = self._client
        problem = "no answer"
        if client is None:
            raise RestreamError("this title was changed meanwhile: start it again", 410)
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(0.5 * attempt)
            try:
                response = client.get(piece.url, headers={**piece.headers, **(headers or {})})
            except Exception as exc:  # noqa: BLE001 - curl errors: the next attempt opens a new connection
                problem = str(exc)
                continue
            if response.status_code < 500:
                return response
            problem = f"error {response.status_code}"
        raise RestreamError(f"{self.item.site}: {problem}")

    def segment(self, track_id: str, index: int | None) -> bytes:
        """Bytes of a segment (the init of the track when *index* is None), still encrypted when the playlist says so."""

        def pick(source: Source) -> Piece:
            track: Track = source.track(track_id)
            if index is None:
                if track.init is None:
                    raise RestreamError("unknown segment", 404)
                return track.init
            if index >= len(track.pieces):
                raise RestreamError("unknown segment", 404)
            return track.pieces[index]

        piece = pick(self.source())
        self.last_used = time.monotonic()
        return piece.data if piece.data is not None else self._fetch(pick).content

    def key(self, track_id: str, index: int) -> bytes:
        """An AES-128 key of the playlist, the file any player would fetch from the site."""

        def pick(source: Source) -> Piece:
            keys = source.track(track_id).keys
            if index >= len(keys):
                raise RestreamError("unknown key", 404)
            return Piece(url=keys[index])

        url = pick(self.source()).url
        if url not in self._keys:
            data = self._fetch(pick).content
            if len(data) != KEY_BYTES:
                raise RestreamError(f"{self.item.site} answered something that is not a key")
            self._keys[url] = data
        return self._keys[url]

    def file_size(self) -> int:
        """Size of a plain MP4, asked once."""
        if not self._file_size:
            self._file_size = self.file_block(0, 1)[1]
        return self._file_size

    def file_block(self, start: int, size: int) -> tuple[bytes, int]:
        """``(bytes from *start*, size of the whole file)`` of a plain MP4."""

        def pick(source: Source) -> Piece:
            if source.file is None:
                raise RestreamError("this title is not a single file", 404)
            return source.file

        response = self._fetch(pick, {"Range": f"bytes={start}-{start + size - 1}"})
        total = (response.headers.get("content-range") or "").rpartition("/")[2].strip()
        if response.status_code != 206 or not total.isdigit():
            raise RestreamError(f"{self.item.site} no longer allows jumping inside the video")
        return response.content, int(total)

    def file_blocks(self, start: int, end: int) -> Iterator[bytes]:
        """The file from *start* to *end* (included), a block at a time: the next one is asked for when the player took the previous one."""
        size = FIRST_BLOCK
        while start <= end:
            data, _total = self.file_block(start, min(size, end - start + 1))
            if not data:
                return
            yield data
            start += len(data)
            size = min(size * 2, MAX_BLOCK)

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                logger.debug("restream: closing the client failed", exc_info=True)


def get_session(item_id: str, resolver: Resolver) -> StreamSession:
    """The running session of a title, started when nobody is playing it."""
    now = time.monotonic()
    with _sessions_lock:
        idle = [key for key, session in _sessions.items() if now - session.last_used > IDLE_SECONDS]
        closed = [_sessions.pop(key) for key in idle]
        session = _sessions.get(item_id)
        if session is None:
            session = _sessions[item_id] = StreamSession(StreamItem.load(item_id), resolver)
        session.last_used = now
    for old in closed:
        old.close()
    return session


def forget_session(item_id: str) -> None:
    """The saved title changed: the next playback starts from it."""
    with _sessions_lock:
        session = _sessions.pop(item_id, None)
    if session is not None:
        session.close()
