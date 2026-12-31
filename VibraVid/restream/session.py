# 11.12.26

import atexit
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from pathlib import Path

from VibraVid.core.decryptor import Decryptor, KeysManager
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
STALE_SECONDS = 2 * IDLE_SECONDS  # a work folder untouched this long belongs to a session that is over, or to a VibraVid that was killed
RENEW_PAUSE = 30.0  # links asked again sooner than this would not be any better
FAILURE_PAUSE = 15.0  # players insist: a title that just failed answers from memory
EXPIRED = frozenset({401, 403, 404, 410})
ATTEMPTS = 3
KEY_BYTES = 16
HEAD_BYTES = 1024 * 1024
FIRST_BLOCK = 512 * 1024
MAX_BLOCK = 4 * 1024 * 1024
WORK_PREFIX = "vibravid-stream-"
NO_KEY = "No key for this title: check the cdm of this service in login.toml, the same one the downloads use"
WRONG_KEY = "key is wrong"
CHANGED = "this title was changed meanwhile: start it again"
NO_WORK_FOLDER = "The temporary folder of this title could not be used: see the VibraVid log"

Resolver = Callable[[StreamItem], list[ResolvedMedia]]
_sessions: dict[str, "StreamSession"] = {}
_sessions_lock = threading.Lock()
_swept = threading.Event()  # the folders left by previous runs are removed once


def playback_plan(item: StreamItem) -> RunPlan:
    """The choices made when the title was added, for every time it is resolved again."""
    return RunPlan.from_mapping({"video_quality": item.quality, "audio_filter": item.audio_filter, "exact_episode": True})


def load_source(media: ResolvedMedia, item: StreamItem) -> Source:
    """The tracks of the title. A protected one also gets its keys: the ones of the service, else asked as a download asks them (CDM, vaults)."""

    def work() -> Source:
        found: list = []
        context_tracker.site_name = item.site
        context_tracker.is_gui = True  # never an interactive choice of the tracks
        context_tracker.hide_manifest_info = True
        with tempfile.TemporaryDirectory(prefix=WORK_PREFIX, ignore_cleanup_errors=True) as folder, playback_plan(item).apply():
            context_tracker.capture_streams = found
            downloader = build_downloader(media, os.path.join(folder, "stream.mkv"))
            downloader.download_id = None  # not a download: it must not show up in the list
            result = downloader.start()
            if not found:
                raise RestreamError(result.error or "The manifest of this title cannot be read")
            source = collect_tracks(found[0])  # refuses what cannot be decrypted before any license is asked
            if any(track.decrypt for track in source.tracks.values()):
                source.drm_keys = service_keys(media.key) or _asked_keys(media, folder)
                if not source.drm_keys:
                    raise RestreamError(NO_KEY, 403)
            return source

    if media.kind == "mp4":
        return direct_source(media.url, media.headers, media.key)
    return _in_thread(work)


def _asked_keys(media: ResolvedMedia, folder: str) -> list[str]:
    """The keys of a protected title, from the same steps as a download, which then stops before downloading."""
    keys: list[str] = []
    context_tracker.capture_streams = None
    context_tracker.capture_keys = keys
    try:
        downloader = build_downloader(media, os.path.join(folder, "keys.mkv"))
        downloader.download_id = None
        downloader.start()
    finally:
        context_tracker.capture_keys = None
    logger.info(f"restream: {len(keys)} key(s) for {media.title or media.url!r}")
    return keys


def service_keys(key) -> list[str]:
    """The keys a service hands over by itself, as "kid:key"."""
    return [f"{kid}:{value}" for kid, value in KeysManager.normalize(key)] if key else []


def direct_source(url: str, headers: dict, key=None) -> Source:
    """A plain MP4: played as it is, as long as the server lets the player jump inside it and it is not protected."""
    source = Source(headers=dict(headers or {}), file=Piece(url=url))
    if key:  # the service says it is encrypted, whatever its bytes say
        raise protection.ProtectedError("This title", "DRM", protection.SINGLE_FILE)
    with media_client(source.headers) as client:
        response = client.get(url, headers={"Range": f"bytes=0-{HEAD_BYTES - 1}"})
    if response.status_code >= 400:
        raise RestreamError(f"The site answered {response.status_code} for this video", response.status_code)
    if response.status_code != 206:
        raise RestreamError("The server of this video does not allow jumping inside it: download it instead", 422)
    protection.check_file(response.content)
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
        self._crypt_lock = threading.Lock()
        self._decryptor: Decryptor | None = None
        self._folder: Path | None = None
        self._inits: dict[str, Path] = {}
        self._clear_inits: dict[str, bytes] = {}
        self._checked: set[str] = set()
        self._live_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._live_cache_lock = threading.Lock()
        self._closed = False  # a request still running after close() makes no new decryptor or folder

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
            failure = RestreamError(f"{self.item.site} could not give this title: see the VibraVid log")
            self._failure = (failure, time.monotonic())
            raise failure from exc

        self._failure = None
        self._client = media_client(source.headers)
        self._resolved_at = time.monotonic()
        self._source = source
        self._keys.clear()
        with self._crypt_lock:
            self._inits.clear()
            self._clear_inits.clear()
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
            raise RestreamError(CHANGED, 410)
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(0.5 * attempt)
            try:
                response = client.get(piece.url, headers={**piece.headers, **(headers or {})})
            except Exception as exc:  # noqa: BLE001 - curl errors: the next attempt opens a new connection
                logger.info(f"restream: {self.item.site} attempt {attempt + 1}/{ATTEMPTS} failed: {exc}")
                problem = "no answer"  # the reason stays in the log: the player only learns that the site did not answer
                continue
            if response.status_code < 500:
                return response
            problem = f"error {response.status_code}"
        raise RestreamError(f"{self.item.site}: {problem}")

    def segment(self, track_id: str, index: int | None) -> bytes:
        """Bytes of a segment (the init of the track when *index* is None): decrypted when the track is protected, still encrypted with AES-128 when the player decrypts it."""
        track = self.source().track(track_id)
        cache_key = (track_id, index) if (track.is_live and index is not None) else None
        if cache_key is not None:
            with self._live_cache_lock:
                cached = self._live_cache.get(cache_key)
                if cached is not None:
                    self._live_cache.move_to_end(cache_key)
                    return cached

        if not track.decrypt:
            data = self._raw_segment(track_id, index)
        else:
            try:
                if index is None:
                    return self._clear_init(track_id)  # asks the site only the first time
                data = self._decrypt(track_id, index, self._raw_segment(track_id, index))
            except OSError as exc:  # the folder went with close(), or the disk is full
                if self._closed:
                    raise RestreamError(CHANGED, 410) from exc
                logger.warning(f"restream: the temporary folder of {self.item.title!r} could not be used: {exc}", exc_info=True)
                raise RestreamError(NO_WORK_FOLDER, 500) from exc

        if cache_key is not None:
            with self._live_cache_lock:
                self._live_cache[cache_key] = data
                self._live_cache.move_to_end(cache_key)
                while len(self._live_cache) > 48:
                    self._live_cache.popitem(last=False)
        return data

    def _raw_segment(self, track_id: str, index: int | None) -> bytes:
        """The bytes the site gives for a segment, as they are."""

        def pick(source: Source) -> Piece:
            track: Track = source.track(track_id)
            if index is None:
                if track.init is None:
                    raise RestreamError("unknown segment", 404)
                return track.init
            if track.is_live:
                return track.live_piece(index)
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

    def _work_folder(self) -> Path:
        """The temporary folder of the session; called with ``_crypt_lock`` held."""
        if self._closed:
            raise RestreamError(CHANGED, 410)
        if self._folder is None:
            if not _swept.is_set():
                _swept.set()
                remove_stale_folders()
            self._folder = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
        return self._folder

    def _init_file(self, track_id: str) -> Path:
        """The init of a protected track as the site gives it: flux reads from it how the fragments are protected."""
        with self._crypt_lock:
            path = self._inits.get(track_id)
        if path is not None:
            return path
        data = self._raw_segment(track_id, None)  # may ask the links again, and they forget the inits of the old ones
        with self._crypt_lock:
            if track_id not in self._inits:  # else another request wrote it meanwhile
                path = self._work_folder() / f"{uuid.uuid4().hex}.init.mp4"  # no name from the address the player asked
                path.write_bytes(data)
                self._inits[track_id] = path
            return self._inits[track_id]

    def _clear_init(self, track_id: str) -> bytes:
        """The init of a protected track without its protection, so that the player reads the decrypted fragments as clear ones."""
        cached = self._clear_inits.get(track_id)  # new links may empty the cache at any moment
        if cached is not None:
            return cached
        source = self._init_file(track_id)
        clear = source.with_name(f"{uuid.uuid4().hex}.clear.mp4")
        try:
            if not self._flux().clear_init(str(source), str(clear)):
                raise RestreamError(f"The {track_id} track of this title could not be prepared for the player: see the VibraVid log")
            data = clear.read_bytes()
        finally:
            clear.unlink(missing_ok=True)
        self._clear_inits[track_id] = data
        return data

    def _decrypt(self, track_id: str, index: int, data: bytes) -> bytes:
        """One fragment of a protected track, decrypted with flux as the live decryption of the downloads does."""
        init = self._init_file(track_id)
        name = uuid.uuid4().hex
        encrypted, clear = init.with_name(f"{name}.m4s"), init.with_name(f"{name}.clear.m4s")
        check = track_id not in self._checked  # the first fragment of each track also proves the key right
        encrypted.write_bytes(data)
        try:
            ok, message, _ = self._flux().decrypt_segment_live(
                str(encrypted), str(clear), self.source().drm_keys, init_path=str(init), key_sanity=check
            )
            if not ok:
                logger.warning(f"restream: fragment {index} of {track_id} in {self.item.title!r} not decrypted: {message}")
                if message and WRONG_KEY in message:
                    raise RestreamError("The key of this title is wrong: see the VibraVid log", 502)
                raise RestreamError(f"A fragment of the {track_id} track could not be decrypted: see the VibraVid log")
            self._checked.add(track_id)
            return clear.read_bytes()
        finally:
            encrypted.unlink(missing_ok=True)
            clear.unlink(missing_ok=True)

    def _flux(self) -> Decryptor:
        with self._crypt_lock:
            if self._closed:
                raise RestreamError(CHANGED, 410)
            if self._decryptor is None:
                self._decryptor = Decryptor()
                self._decryptor._get_flux_daemon()  # started here, once: audio and video fragments arrive together
            return self._decryptor

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                logger.debug("restream: closing the client failed", exc_info=True)
        with self._crypt_lock:
            self._closed = True
            decryptor, self._decryptor = self._decryptor, None
            folder, self._folder = self._folder, None
            self._inits.clear()
            self._clear_inits.clear()
        with self._live_cache_lock:
            self._live_cache.clear()
        if decryptor is not None:
            decryptor.close_flux_daemon()
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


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


def remove_stale_folders() -> None:
    """Work folders of a VibraVid stopped without closing its sessions: no session uses a folder idle for this long again."""
    limit = time.time() - STALE_SECONDS
    for folder in Path(tempfile.gettempdir()).glob(f"{WORK_PREFIX}*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def close_all() -> None:
    """Every session, when VibraVid stops: the temporary folders of the protected titles go with them."""
    with _sessions_lock:
        running = list(_sessions.values())
        _sessions.clear()
    for session in running:
        session.close()


atexit.register(close_all)
