# 13.03.26

import base64
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from VibraVid.core.drm.system import DRMType, _DRMSystems
from VibraVid.core.utils.resolution import stream_height
from VibraVid.core.utils.subtitle_flags import SubFlags, canonical_name

logger = logging.getLogger(__name__)
_SEGMENT_BUILD_LOCK = threading.Lock()  # one deferred segment list is built by one thread


def track_label(s) -> str:
    """Build a short human-readable label for a stream/track (DRM reporting, decrypt-failure logs)."""
    stype = getattr(s, "type", "") or ""

    if stype == "video":
        height = stream_height(s)
        return f"video {height}p" if height else "video"

    if stype == "audio":
        lang = (getattr(s, "language", "") or "").strip()
        if lang and lang.lower() not in ("und", "n/a", ""):
            return f"audio {lang.upper()}"
        return "audio"

    return stype or "stream"


def format_duration(seconds: float) -> str:
    """Compact human-readable duration, e.g. '1h02m', '3m20s', '45s'."""
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


class DRMInfo:
    WIDEVINE_SYSTEM_ID = _DRMSystems.to_system_id(_DRMSystems.WIDEVINE)
    PLAYREADY_SYSTEM_ID = _DRMSystems.to_system_id(_DRMSystems.PLAYREADY)
    FAIRPLAY_SYSTEM_ID = _DRMSystems.to_system_id(_DRMSystems.FAIRPLAY)
    CLEARKEY_SYSTEM_ID = _DRMSystems.to_system_id(_DRMSystems.CLEARKEY)

    def __init__(self):
        self.pssh = None
        self.kid = None
        self.key = None
        self.system_id = None
        self.drm_type = None
        self.default_kid = None
        self.default_kids: list[str] = []
        self.method = None
        self._pssh_by_type: dict[str, str] = {}
        self._all_pssh_by_type: dict[str, list[str]] = {}
        self._drm_types: list[str] = []
        self._key_uri_by_type: dict[str, str] = {}
        self._key_uri_by_pssh: dict[str, str] = {}
        self.display_type: str | None = None

    def _record_pssh(self, drm_type: str, pssh_base64: str) -> None:
        bucket = self._all_pssh_by_type.setdefault(drm_type, [])
        if pssh_base64 not in bucket:
            bucket.append(pssh_base64)

    def _record_key_uri(self, drm_type: str, pssh_base64: str, key_uri: str | None) -> None:
        if not key_uri:
            return
        self._key_uri_by_type[drm_type] = key_uri
        self._key_uri_by_pssh[pssh_base64] = key_uri

    def set_pssh(self, pssh_base64: str, drm_type_hint: str = None, key_uri: str = None) -> None:
        """Register a PSSH (or FairPlay SKD URI) for a DRM system."""
        detected: str | None = None

        # FairPlay SKD URI is not a base64 PSSH box; keep it as opaque value.
        if isinstance(pssh_base64, str) and pssh_base64.lower().startswith("skd:"):
            detected = (drm_type_hint or DRMType.FAIRPLAY).upper()
            self._pssh_by_type[detected] = pssh_base64
            self._record_pssh(detected, pssh_base64)
            self._record_key_uri(detected, pssh_base64, key_uri or pssh_base64)
            if detected not in self._drm_types:
                self._drm_types.append(detected)
            self.pssh = pssh_base64
            self.drm_type = detected
            return

        wrapped = _DRMSystems.wrap_bare_playready_header(pssh_base64)
        if wrapped != pssh_base64:
            logger.info("DRMInfo.set_pssh: detected bare PlayReady header, wrapping in PSSH box")
            pssh_base64 = wrapped
            drm_type_hint = DRMType.PLAYREADY
            for kid in _DRMSystems.extract_kids_from_playready_pro(pssh_base64):
                self.set_kid(kid)

        try:
            from uuid import UUID as _UUID

            from pywidevine.pssh import PSSH as WV_PSSH

            _WV_UUID = _UUID(hex=_DRMSystems.WIDEVINE)
            _PR_UUID = _UUID(hex=_DRMSystems.PLAYREADY)
            _FP_UUID = _UUID(hex=_DRMSystems.FAIRPLAY)
            _CK_UUID = _UUID(hex=_DRMSystems.CLEARKEY)

            wv_obj = WV_PSSH(pssh_base64)
            sid = wv_obj.system_id
            self.system_id = str(sid)

            if sid == _WV_UUID:
                detected = DRMType.WIDEVINE
            elif sid == _PR_UUID:
                detected = DRMType.PLAYREADY
            elif sid == _FP_UUID:
                detected = DRMType.FAIRPLAY
            elif sid == _CK_UUID:
                detected = DRMType.CLEARKEY
            else:
                detected = DRMType.UNKNOWN

        except ImportError:
            pass
        except Exception as exc:
            logger.error(f"DRMInfo.set_pssh [pywidevine] error: {exc}")

        if (not detected or detected == DRMType.UNKNOWN) and (
            (drm_type_hint or "").upper() == DRMType.PLAYREADY or (self.drm_type or "") == DRMType.PLAYREADY
        ):
            try:
                from pyplayready.system.pssh import PSSH as PR_PSSH

                PR_PSSH(pssh_base64)
                detected = DRMType.PLAYREADY
            except ImportError:
                pass
            except Exception as exc:
                logger.error(f"DRMInfo.set_pssh [pyplayready] error: {exc}")

        if not detected or detected == DRMType.UNKNOWN:
            try:
                data = base64.b64decode(pssh_base64)
                if len(data) >= 28 and data[4:8] == b"pssh":
                    sid_bytes = data[12:28]
                    sid_str = "-".join(
                        [
                            sid_bytes[0:4].hex(),
                            sid_bytes[4:6].hex(),
                            sid_bytes[6:8].hex(),
                            sid_bytes[8:10].hex(),
                            sid_bytes[10:16].hex(),
                        ]
                    )

                    self.system_id = sid_str
                    sid_lo = sid_str.lower()
                    if sid_lo == self.WIDEVINE_SYSTEM_ID:
                        detected = DRMType.WIDEVINE
                    elif sid_lo == self.PLAYREADY_SYSTEM_ID:
                        detected = DRMType.PLAYREADY
                    elif sid_lo == self.FAIRPLAY_SYSTEM_ID:
                        detected = DRMType.FAIRPLAY
                    elif sid_lo == self.CLEARKEY_SYSTEM_ID:
                        detected = DRMType.CLEARKEY
                    else:
                        detected = DRMType.UNKNOWN

            except Exception as exc:
                logger.error(f"DRMInfo.set_pssh [manual] error: {exc}")

        if not detected or detected == DRMType.UNKNOWN:
            if drm_type_hint:
                detected = drm_type_hint.upper()
            elif self.drm_type and self.drm_type != DRMType.UNKNOWN:
                detected = self.drm_type
            else:
                detected = DRMType.UNKNOWN

        self._pssh_by_type[detected] = pssh_base64
        self._record_pssh(detected, pssh_base64)
        self._record_key_uri(detected, pssh_base64, key_uri)
        if detected not in self._drm_types:
            self._drm_types.append(detected)

        for pref in (DRMType.WIDEVINE, DRMType.PLAYREADY, DRMType.FAIRPLAY, DRMType.CLEARKEY, DRMType.UNKNOWN):
            if pref in self._pssh_by_type:
                self.pssh = self._pssh_by_type[pref]
                self.drm_type = pref
                break

    def get_pssh_for(self, drm_type: str) -> str | None:
        """Return the PSSH (or FairPlay SKD URI) for *drm_type*, or None if not present."""
        return self._pssh_by_type.get(drm_type.upper())

    def get_all_pssh_for(self, drm_type: str) -> list[str]:
        """All distinct PSSH variants for *drm_type*, in document order (may be empty)."""
        return list(self._all_pssh_by_type.get(drm_type.upper(), []))

    def get_all_drm_types(self) -> list[str]:
        """All DRM types seen in this manifest, in document order (may be empty)."""
        return list(self._drm_types)

    def get_key_uri(self, drm_type: str = None, pssh: str = None) -> str | None:
        """The verbatim ``#EXT-X-KEY`` URI a PSSH was decoded from, query string intact."""
        if pssh and pssh in self._key_uri_by_pssh:
            return self._key_uri_by_pssh[pssh]
        return self._key_uri_by_type.get((drm_type or self.drm_type or "").upper())

    def to_dict(self) -> dict:
        """Return a dict of all DRM info, including every KID and PSSH variant."""
        result: dict = {"widevine": [], "playready": [], "fairplay": []}
        kids = self.get_all_kids() or [self.kid]

        pssh_wv = self.get_pssh_for(DRMType.WIDEVINE)
        if pssh_wv:
            for kid in kids:
                result["widevine"].append(
                    {
                        "pssh": pssh_wv,
                        "type": "Widevine",
                        "kid": kid,
                        "key_uri": self.get_key_uri(DRMType.WIDEVINE, pssh_wv),
                    }
                )
        pssh_pr = self.get_pssh_for(DRMType.PLAYREADY)
        if pssh_pr:
            for kid in kids:
                result["playready"].append(
                    {
                        "pssh": pssh_pr,
                        "type": "PlayReady",
                        "kid": kid,
                        "key_uri": self.get_key_uri(DRMType.PLAYREADY, pssh_pr),
                    }
                )
        pssh_fp = self.get_pssh_for(DRMType.FAIRPLAY)
        if pssh_fp:
            for kid in kids:
                result["fairplay"].append(
                    {
                        "uri": pssh_fp,
                        "type": "FairPlay",
                        "kid": kid,
                        "key_uri": self.get_key_uri(DRMType.FAIRPLAY, pssh_fp),
                    }
                )
        return result

    def add_advertised_type(self, drm_type: str) -> None:
        """Register a DRM system merely *advertised* by the manifest (e.g. HLS ``ALLOWED-CPC``) without an associated PSSH/KID."""
        if drm_type and drm_type not in self._drm_types:
            self._drm_types.append(drm_type)

    def set_kid(self, kid_hex: str) -> None:
        kid = (kid_hex or "").lower().replace("-", "").strip()
        if not kid:
            return

        if kid not in self.default_kids:
            self.default_kids.append(kid)

        if not self.kid:
            self.kid = kid
        if not self.default_kid:
            self.default_kid = kid

    def get_all_kids(self) -> list[str]:
        kids = list(self.default_kids)
        if not kids:
            for candidate in (self.kid, self.default_kid):
                if candidate and candidate not in kids:
                    kids.append(candidate)
        return kids

    def set_key(self, key_hex: str) -> None:
        self.key = key_hex.lower().replace("-", "")

    def set_method(self, scheme_id_uri: str) -> None:
        if not scheme_id_uri:
            return

        s = scheme_id_uri.lower()
        if "cbcs" in s:
            self.method = "cbcs"
        elif "cenc" in s or "mp4protection" in s:
            self.method = "cenc"
        else:
            self.method = scheme_id_uri.split(":")[-1] if ":" in scheme_id_uri else scheme_id_uri

        detected = DRMType.from_scheme(scheme_id_uri)
        if detected and detected != DRMType.UNKNOWN:
            if detected not in self._drm_types:
                self._drm_types.append(detected)

            if not self.drm_type:
                self.drm_type = detected

    def is_encrypted(self) -> bool:
        return bool(self.pssh or self.kid or self.default_kid or self.default_kids or self._pssh_by_type)

    def get_drm_display(self) -> str:
        if self._drm_types:
            return "+".join(self._drm_types)

        if self.drm_type:
            return self.drm_type

        if self.display_type:
            return self.display_type

        if self.default_kids or self.default_kid:
            return "UNK"

        return "-"

    def get_kid_display(self) -> str:
        """Return a comma-separated list of all KIDs, or the single KID/default_kid if none."""
        kids = self.get_all_kids()
        if kids:
            return ",".join(kids)
        
        kid = self.kid or self.default_kid
        return f"{kid}" if kid else ""

    def __repr__(self) -> str:
        if not self.is_encrypted():
            return "DRMInfo(plain)"

        types = "+".join(self._drm_types) if self._drm_types else (self.drm_type or "?")
        return f"DRMInfo({types}, KID={self.get_kid_display()})"


@dataclass
class Segment:
    url: str
    number: int
    seg_type: str = "media"
    size: int = 0
    downloaded: bool = False
    byte_range: str = ""  # e.g. "12132-31195" for byte-range requests
    duration: float = 0.0  # seconds; set by parser when known (e.g. #EXTINF or <S d=…/>)
    estimated_size: int = 0  # bytes; computed from stream bitrate × duration when size == 0
    period_idx: int = 0  # DASH Period this segment belongs to (multi-period manifests)
    encrypted: bool = False  # True when this segment's Period is DRM-protected
    inline_data: bytes | None = None  # segment bytes carried by the manifest itself

    def range_size(self) -> int:
        """Byte length of ``byte_range`` ("a-b", inclusive), 0 when absent or open-ended."""
        start, sep, end = self.byte_range.partition("-")
        if not sep or not start.isdigit() or not end.isdigit():
            return 0
        return max(0, int(end) - int(start) + 1)

    def __repr__(self) -> str:
        dur_s = f", {self.duration:.3f}s" if self.duration else ""
        return f"Segment({self.number}, {self.seg_type}{dur_s})"


@dataclass
class Stream:
    """
    Unified stream descriptor for both HLS and DASH content.
    """

    type: str

    id: str = ""
    resolution: str = ""
    width: int = 0
    height: int = 0
    fps: str = ""
    bitrate: int = 0
    avg_bitrate: int = 0
    codecs: str = ""
    language: str = "und"
    resolved_language: str = ""
    name: str = ""
    channels: str = ""
    role: str = "main"

    # Video-only
    video_range: str = ""
    hdcp_level: str = ""
    scan_type: str = ""
    supplemental_codecs: str = ""

    # Audio-only
    default: bool = False
    autoselect: bool = False
    assoc_language: str = ""
    sample_rate: int = 0

    # Subtitle / Audio flags
    forced: bool = False
    is_cc: bool = False
    instream_id: str = ""
    is_sdh: bool = False
    is_hi: bool = False
    is_ad: bool = False

    # All types
    label: str = ""
    accessibility: str = ""

    drm: DRMInfo = field(default_factory=DRMInfo)

    key_data: bytes | None = None
    iv: str | None = None

    # Smooth Streaming / ISM: raw CodecPrivateData (set by manifest/ism.py, consumed by velora/_ism_postproc.py)
    codec_private_data: bytes | None = None

    playlist_url: str | None = None
    segments: list[Segment] = field(default_factory=list)

    selected: bool = False
    duration: float = 0.0
    format: str = ""
    is_external: bool = False
    supports_live_decryption: bool = True  # Default True, parsers will set False when needed
    is_live: bool = False
    is_wvtt_mp4: bool = False
    time_origin: float = 0.0  # subtitle cues sit on an absolute timeline starting here (seconds), subtracted at merge
    no_range_split: bool = False

    # ── Size estimation ───────────────────────────────────────────────────────
    # Populated by compute_estimated_size(); do not set manually.
    estimated_size: int = 0  # bytes; total stream size estimate
    estimated_size_exact: bool = False  # True when estimated_size is a real byte total (manifest byte ranges / sizes), False when derived from the nominal bitrate

    def add_segment(self, seg: Segment) -> None:
        self.segments.append(seg)

    def defer_segments(self, build: Callable[[], list[Segment]]) -> None:
        """Keep a summary of the current segments, drop them, and rebuild them with ``build()`` on the next read."""
        segs = self.segments
        self.__dict__["_deferred_summary"] = (
            len(segs),
            sum(s.size for s in segs if s.size),
            all(s.size for s in segs if s.seg_type == "media"),
            sum(s.estimated_size for s in segs if s.estimated_size),
        )
        self.__dict__["_segments"] = []
        self.__dict__["_segment_builder"] = build

    @property
    def segments_deferred(self) -> bool:
        """True while the segments are only a builder (nothing has read ``segments`` yet)."""
        return self.__dict__.get("_segment_builder") is not None

    @property
    def segment_count(self) -> int:
        """Number of segments, without building deferred ones."""
        if self.segments_deferred:
            return self.__dict__["_deferred_summary"][0]
        return len(self.segments)

    def __getstate__(self) -> dict:
        # copy / deepcopy / pickle carry the segment list, never the builder (a closure)
        _ = self.segments
        return self.__dict__.copy()

    def compute_estimated_size(self, bitrate_override: int = 0) -> int:
        """
        Compute and store an estimated total size in bytes, then return it.

        Priority order:
        1. Sum of real ``Segment.size`` values (when already downloaded/known).
        2. Sum of ``Segment.estimated_size`` values (pre-filled by parser from
           per-segment durations × bitrate, e.g. from DASH <S d=…/> or
           HLS #EXTINF).
        3. Fallback: ``(avg_bitrate or bitrate or bitrate_override) × duration``
           using the stream-level duration.

        The result is stored in ``self.estimated_size`` and also returned;
        ``self.estimated_size_exact`` tells whether it is a real byte total
        (every media segment has a known size) or a bitrate-derived guess.
        """
        # Deferred segments: the same sums, taken when the segments were dropped
        summary = self.__dict__["_deferred_summary"] if self.segments_deferred else None

        # 1. Real sizes from the manifest (byte ranges) or already-downloaded segments
        real_total = summary[1] if summary else sum(s.size for s in self.segments if s.size)
        if real_total:
            self.estimated_size = real_total
            self.estimated_size_exact = summary[2] if summary else all(s.size for s in self.segments if s.seg_type == "media")
            return self.estimated_size

        self.estimated_size_exact = False

        # 2. Per-segment estimates (set by parser from per-segment duration × bitrate)
        seg_est_total = summary[3] if summary else sum(s.estimated_size for s in self.segments if s.estimated_size)
        if seg_est_total:
            self.estimated_size = seg_est_total
            return self.estimated_size

        # 3. Stream-level fallback: bitrate × total duration
        bw = bitrate_override or self.avg_bitrate or self.bitrate
        if bw and self.duration > 0:
            self.estimated_size = int(bw / 8 * self.duration)
            return self.estimated_size

        self.estimated_size = 0
        return 0

    # ─── Display helpers ───────────────────────────────────────────────────────
    @property
    def bitrate_display(self) -> str:
        bw = self.bitrate
        if bw >= 1_000_000:
            return f"{bw / 1e6:.1f} Mbps"
        if bw >= 1_000:
            return f"{bw / 1e3:.0f} Kbps"
        return f"{bw} bps" if bw else "N/A"

    @property
    def avg_bitrate_display(self) -> str:
        bw = self.avg_bitrate
        if not bw:
            return ""
        if bw >= 1_000_000:
            return f"~{bw / 1e6:.1f} Mbps"
        if bw >= 1_000:
            return f"~{bw / 1e3:.0f} Kbps"
        return f"~{bw} bps"

    @property
    def fps_float(self) -> float:
        try:
            if "/" in str(self.fps):
                num, den = self.fps.split("/")
                return round(float(num) / float(den), 3)
            return float(self.fps)
        except (TypeError, ValueError, ZeroDivisionError):
            return 0.0

    def get_type_display(self) -> str:
        base = {"video": "Video", "audio": "Audio", "subtitle": "Subtitle", "image": "Thumbnail"}.get(
            self.type, self.type.capitalize()
        )
        return f"{base} *EXT" if self.is_external else base

    def get_short_codec(self) -> str:
        from urllib.parse import urlparse

        from VibraVid.core.utils.codec import SUBTITLE_CODEC_MAP
        from VibraVid.core.utils.codec import get_short_codec as _gsc

        codec = _gsc(self.type, self.codecs)
        if codec or self.type != "subtitle":
            return codec

        if self.format:
            fmt = _gsc("subtitle", self.format.lstrip("."))
            if fmt:
                return fmt

        if self.is_wvtt_mp4:
            return "WVTT"

        if self.playlist_url:
            path = urlparse(self.playlist_url).path.lower()
            if "." in path.rsplit("/", 1)[-1]:
                ext = path.rsplit(".", 1)[-1]
                if ext in SUBTITLE_CODEC_MAP:
                    return SUBTITLE_CODEC_MAP[ext]
                if ext == "m3u8":
                    return "VTT"

        return ""

    def get_channel_label(self) -> str:
        from VibraVid.core.utils.codec import get_channel_label as _gcl

        return _gcl(self.channels) if self.channels else ""

    def get_hdr_display(self) -> str:
        vr = (self.video_range or "").upper()
        return vr if vr and vr != "SDR" else ""

    @property
    def encryption_method(self) -> str | None:
        """Encryption mode (cenc/cbcs/SAMPLE-AES…), derived from the attached DRMInfo."""
        return self.drm.method if self.drm else None

    @property
    def sub_flags(self) -> SubFlags:
        """forced / cc / sdh / hi of this stream (see ``utils.subtitle_flags``)."""
        return SubFlags.from_stream(self)

    @property
    def canonical_name(self) -> str:
        """Language plus every flag in canonical order (``ita_forced_sdh``): the token ``select_subtitle`` accepts."""
        return canonical_name(self.language or "und", self.sub_flags)

    def get_flags_display(self) -> str:
        flags = []
        if self.forced:
            flags.append("Forced")
        if self.is_cc:
            flags.append("CC")
        if self.is_sdh:
            flags.append("SDH")
        if self.is_hi:
            flags.append("HI")
        if self.is_ad:
            flags.append("AD")
        if self.default:
            flags.append("Default")
        return f"[{', '.join(flags)}]" if flags else ""

    def __str__(self) -> str:
        """
        Human-readable one-liner for logger.info and debug output.

        Examples:
            Stream(video | id='vid:1920x1080@4500000' | 1920x1080 | 4.5 Mbps | H.264 | SDR)
            Stream(audio | id='audio:ita' | it-IT | 128 Kbps | AAC | Stereo | [Default])
            Stream(subtitle | id='subs:ita-forced' | it-IT | VTT | [Forced])
        """
        try:
            short_codec = self.get_short_codec()
            raw_codec = (self.codecs or "").strip() or None
            if short_codec and raw_codec and short_codec.lower() != raw_codec.lower().split(",")[0]:
                codec = f"{short_codec} ({raw_codec})"
            else:
                codec = short_codec or raw_codec
            
            lang = self.resolved_language or self.language or None
            flags = self.get_flags_display() or None
            drm = self.drm.get_drm_display() if self.drm.is_encrypted() else None
            id_s = f"id={self.id!r}" if self.id else None
            
            seg_count = self.segment_count
            segs_s = f"segs={seg_count}" if seg_count else None
            dur_s = f"~{format_duration(self.duration)}" if self.bitrate and self.duration > 0 else None
            size_s = None
            if self.bitrate and self.duration > 0:
                from VibraVid.core.velora.util.formatting import format_size as _format_size
                est_size = self.compute_estimated_size()
                if est_size:
                    size_s = f"~{_format_size(est_size)}"
            
            kid_s = f"KID={self.drm.get_kid_display()}" if self.drm.is_encrypted() and self.drm.get_kid_display() else None

            if self.type == "video":
                fps_s = f"{self.fps_float:.0f}fps" if self.fps_float else None
                vrange = self.video_range if self.video_range and self.video_range != "SDR" else None
                avg_s = self.avg_bitrate_display or None
                scan_s = self.scan_type if self.scan_type and self.scan_type != "progressive" else None
                parts = [
                    id_s,
                    self.resolution or None,
                    self.bitrate_display if self.bitrate else None,
                    avg_s,
                    codec,
                    fps_s,
                    vrange,
                    scan_s,
                    segs_s,
                    dur_s,
                    size_s,
                    drm,
                    kid_s,
                ]

            elif self.type == "audio":
                ch = self.get_channel_label() or (self.channels if self.channels else None)
                sr = f"{self.sample_rate}Hz" if self.sample_rate else None
                parts = [
                    id_s, lang, self.bitrate_display if self.bitrate else None, codec, ch, sr, flags,
                    segs_s, dur_s, size_s, drm, kid_s,
                ]

            else:  # subtitle
                wvtt_tag = "wvtt-mp4" if self.is_wvtt_mp4 else None
                parts = [id_s, lang, codec, wvtt_tag, flags, segs_s, dur_s, size_s, drm, kid_s]

            filtered = [p for p in parts if p]
            return f"Stream({self.type} | {' | '.join(filtered)})"

        except Exception:
            # Fallback: never raise in __str__
            return f"Stream({self.type}, lang={self.language}, bw={self.bitrate})"

    def __repr__(self) -> str:
        drm_s = f", {self.drm.get_drm_display()}" if self.drm.is_encrypted() else ""
        hdr_s = f", {self.video_range}" if self.video_range and self.video_range != "SDR" else ""
        lang_s = self.resolved_language or self.language

        if self.type == "video":
            return f"Stream(video, {self.resolution}{hdr_s}, {self.bitrate_display}{drm_s})"

        if self.type == "audio":
            flags = self.get_flags_display()
            return f"Stream(audio, {lang_s}{f' {flags}' if flags else ''}, {self.bitrate_display}{drm_s})"

        flags = self.get_flags_display()
        wvtt_s = " [wvtt-mp4]" if self.is_wvtt_mp4 else ""
        return f"Stream({self.type}, {lang_s}{f' {flags}' if flags else ''}{wvtt_s})"


def _get_segments(self: Stream) -> list[Segment]:
    d = self.__dict__
    if d.get("_segment_builder") is not None:
        with _SEGMENT_BUILD_LOCK:  # two track threads reading the same stream build it once
            build = d.get("_segment_builder")
            if build is not None:
                d["_segments"] = build()
                d["_segment_builder"] = None
    return d["_segments"]


def _set_segments(self: Stream, value: list[Segment]) -> None:
    self.__dict__["_segment_builder"] = None
    self.__dict__["_segments"] = value

Stream.segments = property(_get_segments, _set_segments, doc="The stream's segments, built on first read when deferred.")
