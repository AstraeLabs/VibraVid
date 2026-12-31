# 11.12.26

import logging
import math
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from VibraVid.core.decryptor import Decryptor
from VibraVid.core.manifest.custom import substitute
from VibraVid.core.velora.util._dash import read_sidx_index
from VibraVid.utils import config_manager
from VibraVid.utils.http_client import create_client, get_proxy_url

from . import protection
from .items import RestreamError

logger = logging.getLogger(__name__)

VIDEO_ID = "video"
RAW_AUDIO = frozenset({"aac", "ac3", "ec3", "mp3"})  # HLS audio segments that are neither TS nor MP4
FRAGMENT = "m4s"
TRANSPORT = "ts"
DEFAULT_SECONDS = 6.0
NO_FLUX = "This title is protected and flux, which decrypts it, is missing: run VibraVid once to download it, or download the title"


@dataclass(frozen=True)
class Piece:
    url: str
    headers: dict = field(default_factory=dict)  # the ones of this piece only (Range)
    seconds: float = 0.0
    key: tuple[str, str] | None = None  # (address, IV) of an AES-128 segment
    data: bytes | None = None  # already here: carried by the manifest
    discontinuity: bool = False


@dataclass
class Track:
    id: str
    kind: str  # video | audio
    pieces: list[Piece]
    init: Piece | None = None
    extension: str = TRANSPORT
    language: str = ""
    name: str = ""
    bandwidth: int = 0
    width: int = 0
    height: int = 0
    channels: str = ""
    decrypt: bool = False
    live_template: dict | None = None

    @property
    def is_live(self) -> bool:
        return bool(self.live_template)

    def live_window(self, now: float | None = None) -> tuple[int, list[tuple[int, Piece]], bool]:
        """Current sliding live window ``(first_seq, [(seg_num, Piece), ...], is_ended)``."""
        tmpl = self.live_template
        if not tmpl:
            return 0, list(enumerate(self.pieces)), True
        now = time.time() if now is None else float(now)
        dur = float(tmpl["duration"])
        avail = float(tmpl["availability_start"])
        tmpl_start = int(tmpl["start"])
        event_start = tmpl.get("event_start")
        event_end = tmpl.get("event_end")
        window_seconds = float(tmpl.get("window_seconds") or 30.0)
        rep_id = str(tmpl.get("representation_id") or self.id)

        is_ended = False
        live_edge = tmpl_start + math.floor((now - avail - 2 * dur) / dur)
        if event_end is not None and now >= float(event_end):
            live_edge = tmpl_start + math.floor((float(event_end) - avail) / dur)
            is_ended = True

        event_first = (
            max(tmpl_start, tmpl_start + math.floor((float(event_start) - avail) / dur))
            if event_start is not None
            else tmpl_start
        )
        window_segs = max(6, min(int(window_seconds / dur), 15))
        first = max(event_first, live_edge - window_segs + 1)
        if live_edge < first:
            first = live_edge

        entries = [
            (
                seg_num,
                Piece(
                    url=substitute(tmpl["template"], number=seg_num, representation_id=rep_id),
                    seconds=dur,
                ),
            )
            for seg_num in range(first, live_edge + 1)
        ]
        return first, entries, is_ended

    def live_piece(self, seg_num: int) -> Piece:
        """Resolve a single live segment number from ``live_template``."""
        tmpl = self.live_template
        if not tmpl or seg_num < int(tmpl["start"]):
            raise RestreamError("unknown segment", 404)
        dur = float(tmpl["duration"])
        rep_id = str(tmpl.get("representation_id") or self.id)
        return Piece(
            url=substitute(tmpl["template"], number=seg_num, representation_id=rep_id),
            seconds=dur,
        )

    @property
    def keys(self) -> list[str]:
        """Addresses of the AES-128 keys, in the order the playlist numbers them."""
        return list(dict.fromkeys(piece.key[0] for piece in self.pieces if piece.key))


@dataclass
class Source:
    headers: dict
    tracks: dict[str, Track] = field(default_factory=dict)
    file: Piece | None = None  # a plain MP4 has no tracks
    drm_keys: list[str] = field(default_factory=list)  # "kid:key" of the protected tracks

    def track(self, track_id: str) -> Track:
        try:
            return self.tracks[track_id]
        except KeyError:
            raise RestreamError("unknown track", 404) from None


def media_client(headers: dict):
    """HTTP client for the media itself: same proxy or VPN as the downloads (``proxy_scope`` "down")."""
    proxy = get_proxy_url("down") or ""
    return create_client(headers={**headers, "Accept-Encoding": "identity"}, proxies={"http": proxy, "https": proxy}, timeout=request_timeout())


def request_timeout() -> int:
    return config_manager.config.get_int("REQUESTS", "timeout")


def _is_own(stream) -> bool:
    return bool(stream.selected and not stream.is_external)


def collect_tracks(media_downloader) -> Source:
    """The selected video and audio tracks of a parsed manifest, ready to be listed for the player. Raises when a track cannot be played this way.

    A protected track is marked ``decrypt``: its keys are asked afterwards, and only at playback (``session.load_source``).
    """
    streams = list(media_downloader.streams)
    video = next((s for s in streams if s.type == "video" and _is_own(s)), None)
    ranks = {id(s): rank for rank, s in enumerate(getattr(media_downloader, "_audio_pick_order", None) or [])}
    audios = sorted((s for s in streams if s.type == "audio" and _is_own(s)), key=lambda s: ranks.get(id(s), len(ranks)))
    headers = media_downloader._build_headers()
    tracks: dict[str, Track] = {}

    if video is None:
        raise RestreamError("No video track to stream in this title", 422)
    if any(s.is_live and not getattr(s, "live_template", None) for s in (video, *audios)):
        raise RestreamError("Live channels cannot be added to Jellyfin", 422)
    protected = {id(stream) for stream in (video, *audios) if protection.check_stream(stream)}
    if not audios and (media_downloader.manifest_type == "DASH" or any(s.type == "audio" and s.selected for s in streams)):
        raise RestreamError("The audio of this title was not chosen or comes from another source, which cannot be streamed", 422)

    tracks[VIDEO_ID] = _build_track(media_downloader, video, VIDEO_ID, headers, id(video) in protected)
    for stream in audios:
        if media_downloader.manifest_type == "HLS" and not stream.playlist_url:
            continue  # listed in the manifest, but carried by the video segments
        track_id = f"audio{len(tracks)}"
        tracks[track_id] = _build_track(media_downloader, stream, track_id, headers, id(stream) in protected)

    with media_client(headers) as client:
        for track in tracks.values():
            if track.init is not None and not track.decrypt and protection.encrypted_bytes(_init_bytes(client, track.init)):
                track.decrypt = True  # the manifest said nothing, the init does
    if any(track.decrypt for track in tracks.values()):
        _check_decryption(tracks)
    return Source(headers=headers, tracks=tracks)


def _check_decryption(tracks: dict[str, Track]) -> None:
    """Protected tracks are decrypted one fragment at a time, as the live decryption of the downloads does: it needs their init and flux."""
    for track in tracks.values():
        if track.decrypt and track.init is None:
            raise protection.ProtectedError(f"The {track.kind} track", "DRM", protection.TS_SEGMENTS)
    if not Decryptor().flux_path:
        raise RestreamError(NO_FLUX, 422)


def _init_bytes(client, init: Piece) -> bytes:
    if init.data is not None:
        return init.data
    response = client.get(init.url, headers=init.headers)
    response.raise_for_status()
    return response.content


def _build_track(media_downloader, stream, track_id: str, headers: dict, protected: bool = False) -> Track:
    if media_downloader.manifest_type == "HLS":
        entries = media_downloader._plan_hls_segments(stream, media_downloader._fetch_hls_playlist(stream.playlist_url, headers))
        protected = protection.check_segments(stream, entries) or protected
        init, pieces = _hls_pieces(entries)
    elif media_downloader.manifest_type == "DASH":
        init, pieces = _dash_pieces(media_downloader, stream, headers)
    else:
        raise RestreamError(f"{media_downloader.manifest_type} titles cannot be streamed: download it instead", 422)

    if not pieces:
        raise RestreamError(f"The {stream.type} track has no segments", 422)

    return Track(
        id=track_id,
        kind=stream.type,
        pieces=_with_durations(pieces, stream.duration),
        init=init,
        extension=FRAGMENT if init is not None else _raw_extension(pieces[0].url),
        language=(stream.resolved_language or stream.language or "").replace("und", ""),
        name=stream.name or "",
        bandwidth=int(stream.bitrate or 0),
        width=int(stream.width or 0),
        height=int(stream.height or 0),
        channels=str(stream.channels or ""),
        decrypt=protected,
        live_template=getattr(stream, "live_template", None),
    )


def _raw_extension(url: str) -> str:
    """Extension of segments without an init: the CDN's own when it says what they are, else TS (some CDNs disguise it as .jpg or .html)."""
    extension = urlsplit(url).path.lower().rpartition(".")[2]
    return extension if extension in RAW_AUDIO or extension == "mp4" else TRANSPORT


def _hls_pieces(entries: list[dict]) -> tuple[Piece | None, list[Piece]]:
    init, pieces = None, []
    for entry in entries:
        enc = entry.get("enc") or {}
        key = None
        if enc.get("key_url") and str(enc.get("method") or "").upper() == protection.PLAYER_METHOD:
            key = (enc["key_url"], enc.get("iv") or f"{entry.get('sequence', 0):032x}")
        piece = Piece(
            url=entry["url"],
            headers=dict(entry.get("headers") or {}),
            seconds=entry.get("duration", 0.0),
            key=key,
            discontinuity=bool(entry.get("discontinuity")),
        )
        if entry["seg_type"] == "init":
            init = piece
        else:
            pieces.append(piece)
    return init, pieces


def _dash_pieces(media_downloader, stream, headers: dict) -> tuple[Piece | None, list[Piece]]:
    if not media_downloader._flatten_dash_periods(stream):
        raise RestreamError("This title is made of several parts, which cannot be streamed: download it instead", 422)

    media = [s for s in stream.segments if s.seg_type == "media"]
    if len({s.url for s in media}) == 1 and not any(s.byte_range or s.inline_data for s in media):
        return _single_file_pieces(media[0].url, headers)

    init, pieces = None, []
    for segment in stream.segments:
        piece = Piece(
            url=segment.url,
            headers={"Range": f"bytes={segment.byte_range}"} if segment.byte_range else {},
            seconds=segment.duration,
            data=segment.inline_data,
        )
        if segment.seg_type == "init":
            init = init or piece
        else:
            pieces.append(piece)

    if init is None:
        raise RestreamError("This title has no init segment: download it instead", 422)
    if not any(piece.seconds for piece in pieces):
        seconds = media_downloader._segment_durations_from_sidx(
            [{"seg_type": "init", "url": init.url, "headers": init.headers}, *({"seg_type": "media"} for _ in pieces)], headers
        ) if init.data is None else None
        if seconds:
            pieces = [replace(piece, seconds=s) for piece, s in zip(pieces, seconds, strict=True)]
    return init, pieces


def _single_file_pieces(url: str, headers: dict) -> tuple[Piece, list[Piece]]:
    """A track stored as one file: its ``sidx`` box lists the fragments, each one becomes a segment."""
    header_size, refs = read_sidx_index(url, headers, request_timeout())
    if not refs:
        raise RestreamError("This title has no index of its segments, so the player could not seek: download it instead", 422)
    init = Piece(url=url, headers={"Range": f"bytes=0-{header_size - 1}"})
    return init, [Piece(url=url, headers={"Range": f"bytes={start}-{start + size - 1}"}, seconds=seconds) for start, size, seconds in refs]


def _with_durations(pieces: list[Piece], total: float) -> list[Piece]:
    """Segments whose length nobody declares share the length of the track."""
    missing = sum(1 for piece in pieces if piece.seconds <= 0)
    if not missing:
        return pieces
    known = sum(piece.seconds for piece in pieces)
    average = (total - known) / missing if total > known else DEFAULT_SECONDS
    return [piece if piece.seconds > 0 else replace(piece, seconds=average) for piece in pieces]
