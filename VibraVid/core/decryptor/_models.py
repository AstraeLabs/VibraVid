# 01.04.26

import json
import logging
import os
import subprocess
from collections import OrderedDict
from dataclasses import dataclass

from VibraVid.core.utils.codec import get_short_codec
from VibraVid.core.utils.resolution import classify_resolution
from VibraVid.setup import get_flux_path

from ..drm.system import _DRMSystems

logger = logging.getLogger(__name__)

_KNOWN_SCHEMES = {"cenc", "cens", "cbcs", "cbc1", "cbc2", "sample-aes-ts"}
_SAMPLE_AES_TS_STREAM_TYPES = {0xDB, 0xCF}  # H.264 / AAC SAMPLE-AES elementary stream types in MPEG-TS PMT
_EMPTY_MEDIA_INFO: dict = {
    "quality": "",
    "height": 0,
    "language": "",
    "video_codec": "",
    "video_bitrate": 0,
    "video_bitrate_source": "",
    "fps": 0.0,
    "hdr": "",
    "bit_depth": 0,
    "video_profile": "",
    "video_level": 0,
    "pix_fmt": "",
    "aspect_ratio": "",
    "field_order": "",
    "duration": 0.0,
    "size": 0,
    "audio_channels": "",
    "audio_codec": "",
    "audio_tracks": [],
    "audio_flags": "",
    "sub_language": "",
    "sub_flags": "",
    "sub_codec": "",
    "subtitle_tracks": [],
}

# Session cache: avoid re-running `flux -d -j` on the same file within a download.
_DETECT_CACHE_MAX = 512
_detect_cache: "OrderedDict[tuple[str, int, int], EncryptionInfo]" = OrderedDict()
_media_cache: "OrderedDict[tuple[str, int, int], tuple[EncryptionInfo, dict]]" = OrderedDict()



@dataclass
class EncryptionInfo:
    encrypted: bool = False
    scheme: str | None = None
    kid: str | None = None
    pssh_b64: str | None = None
    is_widevine: bool = False
    encrypted_fragments: int = 0
    clear_fragments: int = 0
    has_fragment_signal: bool = False

    @property
    def fully_encrypted(self) -> bool:
        return (
            self.encrypted
            and self.has_fragment_signal
            and self.encrypted_fragments > 0
            and self.clear_fragments == 0
        )

    @property
    def has_clear_lead(self) -> bool:
        return self.encrypted and self.has_fragment_signal and self.clear_fragments > 0


def _run_flux_dump(file_path: str) -> dict | None:
    """Runs `flux -d -j <file_path>` and returns the parsed DumpReport dict, or None."""
    flux_path = get_flux_path()
    if not flux_path:
        return None

    try:
        result = subprocess.run(
            [flux_path, "-d", "-j", file_path],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug(f"flux -d -j failed to run for {file_path}: {exc}")
        return None
    
    if result.returncode != 0:
        logger.warning(f"flux -d -j exited {result.returncode} for {file_path} ({flux_path}): {result.stderr.strip()}")
        return None
    
    try:
        return json.loads(result.stdout)
    except (ValueError, json.JSONDecodeError) as exc:
        logger.debug(f"flux -d -j produced no JSON for {file_path}: {exc}")
        return None


def _parse_flux_json(report: dict) -> EncryptionInfo:
    """Turns a `flux -d -j` DumpReport into EncryptionInfo."""
    info = EncryptionInfo()

    pssh_systems = [s for s in (report.get("pssh_systems") or []) if s]
    info.is_widevine = "widevine" in pssh_systems

    streams = report.get("streams") or []
    for stream in streams:
        if stream.get("is_encrypted"):
            info.encrypted = True
            if info.kid is None:
                kid = (stream.get("crypto") or {}).get("default_kid")
                if kid:
                    info.kid = kid

        enc_frags = stream.get("encrypted_fragments")
        clear_frags = stream.get("clear_fragments")
        if enc_frags is not None or clear_frags is not None:
            info.has_fragment_signal = True
            try:
                info.encrypted_fragments += int(enc_frags or 0)
            except (TypeError, ValueError):
                pass
            try:
                info.clear_fragments += int(clear_frags or 0)
            except (TypeError, ValueError):
                pass

    first_scheme: str | None = None
    for stream in streams:
        scheme = (stream.get("crypto") or {}).get("scheme")
        if not scheme:
            continue
        scheme = scheme.lower()
        if first_scheme is None:
            first_scheme = scheme
        if info.scheme is None and scheme in _KNOWN_SCHEMES:
            info.scheme = scheme

    if info.scheme is None:
        info.scheme = first_scheme

    if pssh_systems:
        info.encrypted = True

    if info.encrypted:
        info.pssh_b64 = _select_preferred_pssh(info.is_widevine, info.kid)

    return info


def _select_preferred_pssh(is_widevine: bool, kid: str | None) -> str | None:
    """Return a real base64 Widevine PSSH box synthesized from the KID."""
    if not is_widevine or not kid:
        return None

    try:
        return _DRMSystems.build_widevine_pssh_from_kid(kid)
    except Exception as exc:
        logger.debug(f"Widevine PSSH synthesis failed for KID {kid}: {exc}")
        return None


def _flux_media_metadata(report: dict) -> dict:
    """Extract the same shape of metadata as ``get_media_metadata()`` (quality/codec/language) directly from a `flux -d -j`"""
    info = dict(_EMPTY_MEDIA_INFO)
    languages_found: list[str] = []
    acodecs_found: list[str] = []
    audio_tracks: list[dict] = []
    sub_languages_found: list[str] = []
    subtitle_tracks: list[dict] = []

    for stream in report.get("streams") or []:
        stype = (stream.get("stream_type") or "").lower()
        codec_string = stream.get("codec_string") or ""
        lang = (stream.get("language") or "").strip()
        lang_up = lang.upper() if lang and lang.lower() != "und" else ""

        if stype == "video" and not info["video_codec"]:
            info["height"] = stream.get("height") or 0
            info["quality"] = classify_resolution(stream.get("width"), stream.get("height"))
            info["video_codec"] = get_short_codec("video", codec_string)
            info["video_bitrate"] = stream.get("avg_bitrate") or 0
            info["video_bitrate_source"] = "flux" if info["video_bitrate"] else ""
            info["duration"] = float(stream.get("duration_seconds") or 0)

        elif stype == "audio":
            short = get_short_codec("audio", codec_string)
            if lang_up and lang_up not in languages_found:
                languages_found.append(lang_up)
            if short and short not in acodecs_found:
                acodecs_found.append(short)
            
            channels = int(stream.get("num_channels") or 0)
            channels_label = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}.get(channels, f"{channels}.0" if channels else "")
            audio_tracks.append({"language": lang_up or "UND", "codec": short, "channels": channels_label, "sample_rate": int(stream.get("sampling_frequency") or 0)})

        elif stype in ("subtitle", "text"):
            if not info["sub_codec"]:
                info["sub_codec"] = get_short_codec("subtitle", codec_string)
            if lang_up and lang_up not in sub_languages_found:
                sub_languages_found.append(lang_up)
            subtitle_tracks.append({"language": lang_up or "UND"})

    info["language"] = "-".join(languages_found)
    info["audio_codec"] = "-".join(acodecs_found)
    info["audio_tracks"] = audio_tracks
    info["audio_channels"] = audio_tracks[0]["channels"] if audio_tracks else ""
    info["sub_language"] = "-".join(sub_languages_found)
    info["subtitle_tracks"] = subtitle_tracks
    return info


def _detect_cache_key(file_path: str) -> tuple[str, int, int] | None:
    try:
        st = os.stat(file_path)
        return (os.path.abspath(file_path), st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _detect_mpegts_sample_aes(file_path: str) -> EncryptionInfo | None:
    """Detect HLS SAMPLE-AES inside an MPEG-TS file by checking PAT/PMT for stream_type 0xDB (H.264) or 0xCF (AAC)."""
    try:
        with open(file_path, "rb") as fh:
            head = fh.read(188 * 64)
    except OSError:
        return None

    if len(head) < 376 or head[0] != 0x47 or head[188] != 0x47:
        return None

    pmt_pids: set[int] = set()
    
    # Pass 1: find PMT PIDs from PAT (PID 0)
    for off in range(0, len(head) - 187, 188):
        if head[off] != 0x47:
            break
        pid = ((head[off + 1] & 0x1F) << 8) | head[off + 2]
        if pid != 0:
            continue
        pusi = (head[off + 1] & 0x40) != 0
        afc = (head[off + 3] >> 4) & 0x03
        if afc not in (1, 3):
            continue
        pos = off + 4 + (1 + head[off + 4] if afc == 3 else 0)
        if pusi and pos < off + 188:
            pos += 1 + head[pos]
        if pos + 8 > off + 188 or head[pos] != 0x00:
            continue
        sec_len = ((head[pos + 1] & 0x0F) << 8) | head[pos + 2]
        end = min(off + 188, pos + 3 + sec_len - 4)
        cur = pos + 8
        while cur + 4 <= end:
            prog = (head[cur] << 8) | head[cur + 1]
            p_pid = ((head[cur + 2] & 0x1F) << 8) | head[cur + 3]
            if prog != 0:
                pmt_pids.add(p_pid)
            cur += 4

    # Pass 2: inspect PMT elementary stream types
    for off in range(0, len(head) - 187, 188):
        if head[off] != 0x47:
            break
        pid = ((head[off + 1] & 0x1F) << 8) | head[off + 2]
        if pid not in pmt_pids:
            continue
        pusi = (head[off + 1] & 0x40) != 0
        afc = (head[off + 3] >> 4) & 0x03
        if afc not in (1, 3):
            continue
        pos = off + 4 + (1 + head[off + 4] if afc == 3 else 0)
        if pusi and pos < off + 188:
            pos += 1 + head[pos]
        if pos + 12 > off + 188 or head[pos] != 0x02:
            continue
        sec_len = ((head[pos + 1] & 0x0F) << 8) | head[pos + 2]
        prog_info_len = ((head[pos + 10] & 0x0F) << 8) | head[pos + 11]
        end = min(off + 188, pos + 3 + sec_len - 4)
        cur = pos + 12 + prog_info_len
        while cur + 5 <= end:
            stream_type = head[cur]
            if stream_type in _SAMPLE_AES_TS_STREAM_TYPES:
                return EncryptionInfo(encrypted=True, scheme="sample-aes-ts")
            es_info_len = ((head[cur + 3] & 0x0F) << 8) | head[cur + 4]
            cur += 5 + es_info_len

    return EncryptionInfo(encrypted=False)


def detect_encryption_info(file_path: str) -> EncryptionInfo:
    """Detect encryption metadata via `flux -d -j` (or MPEG-TS PMT scan for HLS SAMPLE-AES)."""
    cache_key = _detect_cache_key(file_path)
    if cache_key is not None and cache_key in _detect_cache:
        _detect_cache.move_to_end(cache_key)
        return _detect_cache[cache_key]

    ts_info = _detect_mpegts_sample_aes(file_path)
    if ts_info is not None:
        info = ts_info
    else:
        report = _run_flux_dump(file_path)
        if report is None or not report.get("streams"):
            info = EncryptionInfo()
        else:
            info = _parse_flux_json(report)

    if cache_key is not None:
        _detect_cache[cache_key] = info
        _detect_cache.move_to_end(cache_key)
        if len(_detect_cache) > _DETECT_CACHE_MAX:
            _detect_cache.popitem(last=False)
    return info


def detect_media_info(file_path: str) -> tuple[EncryptionInfo, dict]:
    """Single `flux -d -j` pass returning BOTH encryption info and label-ready media metadata."""
    cache_key = _detect_cache_key(file_path)
    if cache_key is not None and cache_key in _media_cache:
        _media_cache.move_to_end(cache_key)
        return _media_cache[cache_key]

    report = _run_flux_dump(file_path)
    if report is None or not report.get("streams"):
        result = (EncryptionInfo(), dict(_EMPTY_MEDIA_INFO))
    else:
        result = (_parse_flux_json(report), _flux_media_metadata(report))

    if cache_key is not None:
        _media_cache[cache_key] = result
        _media_cache.move_to_end(cache_key)
        if len(_media_cache) > _DETECT_CACHE_MAX:
            _media_cache.popitem(last=False)
    
    return result
