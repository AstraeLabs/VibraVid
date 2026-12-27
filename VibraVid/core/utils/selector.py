# 13.03.26

import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from types import SimpleNamespace

from VibraVid.core.utils.codec import DV_CODEC_PREFIXES, get_codec_token
from VibraVid.core.utils.language import canonical_iso639_2, resolve_iso639_1, resolve_locale
from VibraVid.core.utils.resolution import parse_height, stream_height
from VibraVid.core.utils.subtitle_flags import (
    AD,
    AUDIO_WORDS,
    FLAG_ORDER,
    NORMAL,
    REQUEST_WORDS,
    SubFlags,
    flags_satisfy,
    split_lang_flags,
    split_request,
)
from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)

_AUDIO_SLOT_TOKEN_RE = re.compile(r"^(\d+)([A-Za-z][A-Za-z_-]*)$")
_AUDIO_SLOT_RESERVED = {"best", "worst", "all", "false", "default", "non-default"}
NON_MUXABLE_AUDIO_CODECS = frozenset({"dtsx"})
NON_MUXABLE_AUDIO_ID_PREFIXES = ("dts-x", "atmos")
_UNSUPPORTED_VIDEO_CODEC_PREFIXES = ("vp09", "vp90", "vp08", "av01", "av1")
_LANG_FLAG_AFFIXES = frozenset(REQUEST_WORDS)
_CODEC_FAMILIES = {
    "hevc": ("hvc1", "hev1", "hevc", "h265"),
    "avc": ("avc1", "avc3", "avc", "h264"),
    "av1": ("av01", "av1"),
    "vp9": ("vp09", "vp9"),
}



def split_audio_slots(raw: str) -> dict[int, str] | None:
    """Detect exclusive-priority slots in a select_audio/select_subtitle value, e.g. "1ita|2eng"."""
    r = (raw or "").strip()
    if not r or "=" in r or r.lower() in _AUDIO_SLOT_RESERVED:
        return None

    tokens = [t.strip() for t in re.split(r"[|\s]+", r) if t.strip()]
    if not any(_AUDIO_SLOT_TOKEN_RE.match(t) for t in tokens):
        return None

    slots: dict[int, list[str]] = {}
    for t in tokens:
        m = _AUDIO_SLOT_TOKEN_RE.match(t)
        slot_num, lang = (int(m.group(1)), m.group(2)) if m else (1, t)
        slots.setdefault(slot_num, []).append(lang)

    return {num: "|".join(langs) for num, langs in slots.items()}


def split_filter_groups(raw) -> list[str]:
    """The independent filters of a value, separated by ";": "ita|eng,AAC;ger,EAC3" -> ["ita|eng,AAC", "ger,EAC3"]. A value without ";" is one group."""
    text = str(raw or "").strip()
    return [group.strip() for group in text.split(";") if group.strip()] or [text]


def _audio_language_tokens(langs: str) -> str:
    """The languages of an audio filter's tokens: "ita_normal|ad" -> "ita". "ad", "normal", "default" and "non-default" alone name no language, "_normal" only narrows one ("ita_ad" stays a language token)."""
    kept: list[str] = []
    for token in re.split(r"[|\s]+", langs or ""):
        lowered = token.lower()
        if not token or lowered in AUDIO_WORDS:
            continue
        if lowered.endswith(f"_{NORMAL}"):
            token = token[: -len(NORMAL) - 1]
            lowered = token.lower()
        if lowered in ("default", "non-default"):
            continue
        kept.append(token)
    return "|".join(kept)


def _filter_wants_ad(langs: str | None) -> bool:
    """True when an audio filter explicitly asks for Audio Description tracks (e.g. ``ad``, ``ita_ad``, ``default_ad``)."""
    if not langs:
        return False
    return any(
        t == AD or t.endswith(f"_{AD}")
        for t in (tok.strip().lower() for tok in re.split(r"[|\s]+", langs) if tok.strip())
    )


def filter_language_groups(raw: str, stream_type: str, keep_words: bool = False) -> list[str]:
    """The languages a filter asks for, "|"-joined, one entry per exclusive-priority slot ("1ita|2eng" -> ["ita", "eng"]) or one for a plain filter ("ita|eng,AAC" -> ["ita|eng"]). With ";" groups every group is downloaded, so their languages come as one entry ("ita|eng,AAC;ger,EAC3" -> ["ita|eng|ger"]). Empty for filters that name no language ("best", "all", "false", a codec or an id).

    For audio the words "ad" / "normal" name no language and "ita_normal" is "ita", unless *keep_words* (to match a track against the filter).
    """
    groups = split_filter_groups(raw)
    found: list[str] = []
    for group in groups:
        if group.lower() in _AUDIO_SLOT_RESERVED:
            continue
        slots = split_audio_slots(group)
        found += [slots[num] for num in sorted(slots)] if slots else [FilterSpec.parse(group, stream_type).langs or ""]
    if stream_type == "audio" and not keep_words:
        found = [_audio_language_tokens(langs) for langs in found]
    found = [langs for langs in found if langs]
    return ["|".join(found)] if len(groups) > 1 and found else found


def filter_language_order(raw: str, stream_type: str, keep_words: bool = False) -> list[str]:
    """Language tokens of a select_audio/select_subtitle value in the order they rank: as written ("ita|eng", "ita eng", "l=ita|eng"), slots by number ("2eng|1ita" -> ita, eng), ";" groups one after the other. Empty for filters that name no language ("best", "all", "false", a codec or an id)."""
    tokens: list[str] = []
    for langs in filter_language_groups(raw, stream_type, keep_words):
        for token in re.split(r"[|\s]+", langs):
            if token and token.lower() not in ("best", "worst") and token not in tokens:
                tokens.append(token)
    return tokens


def _bitrate(s) -> int:
    return getattr(s, "bitrate", 0) or 0


def _language(s) -> str:
    return (getattr(s, "language", "") or "").strip().lower()


def _resolved_language(s) -> str:
    return (getattr(s, "resolved_language", "") or "").strip().lower()


def _codecs(s) -> str:
    return (getattr(s, "codecs", "") or "").strip().lower()


# CUSTOM (forse da rivedere)
def configured_mux_dtsx() -> bool:
    legacy = config_manager.config.get_bool("CODEC", "mux_dtsx", default=False)
    return config_manager.config.get_bool("PROCESS", "mux_dtsx", default=False) or legacy


def _is_unmuxable_audio(s, mux_dtsx: bool = False) -> bool:
    if getattr(s, "type", "") != "audio":
        return False
    
    codecs = _codecs(s)
    if any(bad in codecs for bad in NON_MUXABLE_AUDIO_CODECS):
        return not mux_dtsx
    
    if codecs:
        return False
    
    stream_id = (getattr(s, "id", "") or "").strip().lower()
    if not stream_id.startswith(NON_MUXABLE_AUDIO_ID_PREFIXES):
        return False
    return not mux_dtsx

def _codec_family(codecs: str) -> str:
    """The codec family a codec string or user token belongs to ("hvc1.2.4" and "H265" -> "hevc"), "" when unknown."""
    codecs = (codecs or "").strip().lower()
    return next((family for family, prefixes in _CODEC_FAMILIES.items() if codecs.startswith(prefixes)), "")


def _is_h265(s) -> bool:
    return _codec_family(_codecs(s)) == "hevc"


def _is_hdr10(s) -> bool:
    return (getattr(s, "video_range", "") or "").strip().lower() in {"hdr10", "hdr10+"}


def _is_dv(s) -> bool:
    codecs = (getattr(s, "codecs", "") or "").lower()
    if any(token.strip().startswith(DV_CODEC_PREFIXES) for token in codecs.split(",")):
        return True
    return (getattr(s, "video_range", "") or "").upper() == "DV"


def _native_dv_codec(s) -> str:
    """The Dolby Vision codec a stream already carries an RPU for, if any."""
    for token in (getattr(s, "supplemental_codecs", "") or "").lower().split(","):
        token = token.strip().split("/")[0]
        if token.startswith(DV_CODEC_PREFIXES):
            return token

    for codecs in (getattr(s, "codecs", "") or "").lower().split(","):
        codecs = codecs.strip()
        if codecs.startswith(DV_CODEC_PREFIXES):
            return codecs

    if (getattr(s, "video_range", "") or "").upper() == "DV":
        return "dv"

    return ""


def _is_encrypted(s) -> bool:
    drm = getattr(s, "drm", None)
    return bool(drm and drm.is_encrypted())


def _stream_id(s) -> str:
    sid = (getattr(s, "id", "") or "").strip()
    if not sid or sid in ("EXT",) or sid.startswith("vid:"):
        return ""
    return sid


@dataclass
class FilterSpec:
    """
    Parsed, structured representation of a user filter string.

    Accepted user-facing formats
    ----------------------------
    "best" / "worst"                        select best or worst stream
    "all"                                   select all streams
    "default"                               select only stream(s) with default=True
    "non-default"                           select only stream(s) with default=False
    "false"                                 drop (no download)
    "1080"                                  height constraint (video)
    "1920,H265"                             height + codec (video)
    ",H265"                                 codec only (video)
    "H265"                                  codec only bare (video)
    "1080|best"                             height with fallback to best (video)
    "1080|best,H265"                        height + codec with fallback to best (video)
    "ita|it" or "ita it"                    language tokens (audio/sub) — pipe or space separated
    "ita|it,AAC"                            language + codec (audio)
    ",AAC"                                  codec only (audio)
    "ita|best"                              language with fallback to best (audio)
    "ita|best,AAC"                          language + codec with fallback to best (audio)
    "r=1080:c=hvc1:f=best"                  native passthrough (resolution, codec, fallback)
    "i=audio_128k_en:f=best"                id-based (real manifest IDs).
    "b=1000-8000:f=best"                    bitrate range in kbps, best within range (video).
    "b=-8000:f=best"                        bitrate cap (no lower bound), best within range (video).

    Native `key=value` keys (short or long form, both accepted):
    r/res, l/lang/langs, c/codec/codecs, b/bitrate, i/id, f/for.
    E.g. "l=ita:c=aac:f=best" combines language + codec + fallback for audio.
    """

    drop: bool = False
    select_all: bool = False
    select_best: bool = True

    res: str | None = None
    langs: str | None = None
    codec: str | None = None
    id: str | None = None
    bitrate_min: int | None = None
    bitrate_max: int | None = None
    fallback_to_best: bool = False
    explicit_fallback: bool = False
    select_default: bool | None = None  # None=no filter, True=only default, False=only non-default
    extra: dict = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: str, stream_type: str) -> "FilterSpec":
        spec = cls()
        r = (raw or "").strip()

        if not r or r.lower() == "false":
            spec.drop = True
            return spec
        if r.lower() == "all":
            spec.select_all = True
            return spec
        if r.lower() == "best":
            return spec
        if r.lower() == "worst":
            spec.select_best = False
            return spec
        if r.lower() == "default":
            spec.select_default = True
            return spec
        if r.lower() == "non-default":
            spec.select_default = False
            return spec

        if "=" in r:
            spec._parse_native(r, stream_type)
            return spec

        # Split by comma to extract codec part if present
        parts = r.split(",", 1)
        primary = parts[0].strip()
        codec_s = parts[1].strip() if len(parts) > 1 else ""

        # Check for fallback strategy in codec part (e.g., "ac-3|best")
        if codec_s and "|" in codec_s:
            codec_parts = codec_s.split("|", 1)
            codec_part = codec_parts[0].strip()
            fallback_part = codec_parts[1].strip().lower()

            if fallback_part in ("best", "worst"):
                spec.explicit_fallback = True
                if fallback_part == "best":
                    spec.fallback_to_best = True
                elif fallback_part == "worst":
                    spec.fallback_to_best = False
                    spec.select_best = False

                codec_s = codec_part

        if codec_s:
            spec.codec = get_codec_token(codec_s, stream_type)

        if not primary:
            return spec

        # "best,H265" / "worst,H265" (also "best,AAC" for audio): explicit best/worst directive combined with a codec constraint.
        if primary.lower() in ("best", "worst"):
            spec.select_best = primary.lower() == "best"
            spec.explicit_fallback = True
            spec.fallback_to_best = spec.select_best
            return spec

        # Check for fallback strategy pattern (e.g., "1080|best", "ita|best")
        # Only trigger if primary contains "|" AND the second part is "best" or "worst"
        if "|" in primary:
            parts_pipe = primary.split("|", 1)
            constraint_part = parts_pipe[0].strip()
            fallback_part = parts_pipe[1].strip().lower()

            # Check if this is a fallback strategy pattern (second part is "best" or "worst")
            if fallback_part in ("best", "worst"):
                spec.explicit_fallback = True
                if fallback_part == "best":
                    spec.fallback_to_best = True
                elif fallback_part == "worst":
                    spec.fallback_to_best = False
                    spec.select_best = False

                # Now parse the constraint part (first part)
                height = parse_height(constraint_part)
                if height is not None:
                    # Video height constraint: "1080|best" (also accepts "1080p|best")
                    spec.res = str(height)
                    return spec
                else:
                    # Language/audio constraint: "ita|best"
                    spec.langs = "|".join(t.strip() for t in re.split(r"[|\s]+", constraint_part) if t.strip())
                    return spec

        # Original logic for resolution constraint
        height = parse_height(primary)
        if height is not None:
            spec.res = str(height)
            return spec

        # Original logic for codec-only patterns
        if not codec_s and "|" not in primary and " " not in primary:
            translated = get_codec_token(primary, stream_type)
            if translated.lower() != primary.lower():
                spec.codec = translated
                return spec

        # Language/subtitle tokens (including patterns like "ita|it", "ita it")
        raw_langs = primary
        spec.langs = "|".join(t.strip() for t in re.split(r"[|\s]+", raw_langs) if t.strip())
        return spec

    def _parse_native(self, r: str, stream_type: str) -> None:
        for_val = None
        for seg in r.split(":"):
            if "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k in ("r", "res"):
                self.res = v
            elif k in ("l", "lang", "langs"):
                self.langs = v
            elif k in ("c", "codec", "codecs"):
                self.codec = v
            elif k in ("i", "id"):
                self.id = v
            elif k in ("b", "bitrate"):
                self._parse_bitrate_range(v)
            elif k in ("f", "for"):
                for_val = v.lower()
            else:
                logger.warning(f"StreamSelector: unrecognized native filter key {k!r} in {r!r} -- stored under extra and NOT applied to selection")
                self.extra[k] = v

        if for_val == "all":
            self.select_all = True
            self.select_best = True
        elif for_val == "worst":
            self.select_best = False
            self.explicit_fallback = True
        elif for_val == "best":
            self.explicit_fallback = True
            self.fallback_to_best = True

    def _parse_bitrate_range(self, v: str) -> None:
        """Parse a bitrate spec in kbps: 'MIN-MAX', '-MAX' (cap only), 'MIN-' (floor
        only), or a bare 'MAX' (cap only, e.g. "bitrate=8000" = no higher than 8000)."""
        v = v.strip()
        m = re.match(r"^(\d*)-(\d*)$", v)
        if m:
            lo, hi = m.group(1), m.group(2)
            self.bitrate_min = int(lo) if lo else None
            self.bitrate_max = int(hi) if hi else None
            return

        try:
            self.bitrate_min = None
            self.bitrate_max = int(v)
        except ValueError:
            self.bitrate_min = None
            self.bitrate_max = None


# ─────────────────────────────────────────────────────────────────────────────
# Selection result
# ─────────────────────────────────────────────────────────────────────────────


def video_filter_height(spec: str | None = None) -> int:
    """The height a video filter asks for (``1080``, ``4k,HEVC``, ``r=2160:f=best``), 0 when it names none (best, worst, a codec). Default: the run's ``select_video`` / ``-sv``. For services that must choose the codec, the DRM or the file before there is a manifest to select from."""
    if spec is None:
        spec = config_manager.config.get("DOWNLOAD", "select_video", default="")
    return parse_height(FilterSpec.parse(str(spec or ""), "video").res) or 0


@dataclass
class SelectionResult:
    """
    What StreamSelector found after progressive fallback.

    matched_res       Normalised HEIGHT string (not width). "1920" input on a 1920×1080 stream -> matched_res="1080".
    matched_langs     Pipe-separated ACTUAL stream language tags, e.g. "it-IT|en-US".
    matched_codec     Downloader codec token, e.g. "hvc1".
    matched_ids       Pipe-separated real manifest IDs (synthetic vid: excluded).
    extra             Passthrough key-values for the formatter (bwMin, bwMax, ...).
    """

    streams: list = field(default_factory=list)

    matched_res: str | None = None
    matched_langs: str | None = None
    matched_codec: str | None = None
    matched_ids: str | None = None
    extra: dict = field(default_factory=dict)

    drop: bool = False
    no_match: bool = False
    select_all: bool = False
    select_best: bool = True


class BaseFormatter(ABC):
    @abstractmethod
    def format(self, result: SelectionResult) -> str:
        """
        Return the CLI filter string for this track.

        Return values with special meaning (recognised by wrappers):
          "false"  -> drop / skip this track type
          "all"    -> pass all tracks of this type
          "best"   -> select the single best stream
          "worst"  -> select the single worst stream
        """


class StreamSelectorFormatter(BaseFormatter):
    """Converts a SelectionResult to a stream-selection argument string."""

    @staticmethod
    def _dedup_real_ids(matched_ids: str | None) -> str | None:
        """Strip synthetic 'vid:...' IDs and deduplicate."""
        if not matched_ids:
            return None
        seen: set = set()
        result: list[str] = []
        for i in matched_ids.split("|"):
            i = i.strip()
            if i and not i.startswith("vid:") and i not in seen:
                seen.add(i)
                result.append(i)
        return "|".join(result) if result else None

    @staticmethod
    def _bw_range(stream) -> str | None:
        """Return 'bwMin=N-10:bwMax=N+10' from stream.bitrate (kbps), or None."""
        bw = _bitrate(stream)
        if not bw:
            return None
        kbps = bw // 1000
        return f"bwMin={kbps - 10}:bwMax={kbps + 10}"

    @staticmethod
    def _stream_codecs(stream) -> str | None:
        """Return raw codecs string from stream, or None.
        For video streams, extract only the first codec (video codec, not audio).
        """
        c = (getattr(stream, "codecs", "") or "").strip()
        if not c:
            return None
        # For video streams, extract only the video codec (first element before comma)
        stream_type = getattr(stream, "type", "").lower()
        if stream_type == "video":
            first_codec = c.split(",")[0].strip()
            return first_codec if first_codec else None
        return c

    def format(self, result: SelectionResult) -> str:
        if result.drop:
            return "false"

        has_filters = bool(
            result.matched_ids or result.matched_res or result.matched_langs or result.matched_codec or result.extra
        )
        if result.select_all and not has_filters:
            return "all"
        if not has_filters:
            return "best" if result.select_best else "worst"

        real_ids = self._dedup_real_ids(result.matched_ids)

        if len(result.streams) > 1:
            return self._format_multi(result, real_ids)

        return self._format_single(result, real_ids)

    def _format_multi(self, result: SelectionResult, real_ids: str | None) -> str:
        """
        Multiple selected streams.

        Audio (multi-lang):
          • Has real IDs  -> id='\bA\b|\bB\b'  (no for=, downloader picks all matching)
          • No real IDs   -> lang='ita|it':codecs=...:for=allN
        """
        parts: list[str] = []

        if real_ids and not result.matched_res:
            id_tokens = [i.strip() for i in real_ids.split("|") if i.strip()]
            id_pattern = "|".join(rf"\b{i}\b" for i in id_tokens)
            parts.append(f"id='{id_pattern}'")
            for k, v in result.extra.items():
                parts.append(f"{k}={v}")

            parts.append("for=all")
            return ":".join(parts)

        # Fallback: language filter + optional codec + for=allN
        if result.matched_langs:
            raw_tokens = [t.strip().lower() for t in result.matched_langs.split("|") if t.strip()]
            seen_t: set = set()
            unique: list[str] = []
            for t in raw_tokens:
                if t not in seen_t:
                    seen_t.add(t)
                    unique.append(t)
            parts.append(f"lang='{('|'.join(unique))}'")
        if result.matched_codec:
            parts.append(f"codecs={result.matched_codec}")
        for k, v in result.extra.items():
            parts.append(f"{k}={v}")
        n = len(result.streams)
        parts.append(f"for=all{n}")
        return ":".join(parts)

    def _format_single(self, result: SelectionResult, real_ids: str | None) -> str:
        """
        Single selected stream (video or audio/subtitle).
        """
        parts: list[str] = []
        stream = result.streams[0] if result.streams else None

        if real_ids and not result.select_all:
            id_tokens = [i.strip() for i in real_ids.split("|") if i.strip()]
            if len(id_tokens) == 1:
                id_pattern = rf"\b{id_tokens[0]}\b"
                parts.append(f"id='{id_pattern}'")
                for k, v in result.extra.items():
                    parts.append(f"{k}={v}")
                parts.append(f"for={'best' if result.select_best else 'worst'}")
                return ":".join(parts)

        if result.matched_res:
            parts.append(f"res={result.matched_res}")
            if stream:
                raw_codec = self._stream_codecs(stream)
                if raw_codec:
                    parts.append(f"codecs={raw_codec}")
                bw = self._bw_range(stream)
                if bw:
                    parts.append(bw)
            elif result.matched_codec:
                parts.append(f"codecs={result.matched_codec}")
            for k, v in result.extra.items():
                parts.append(f"{k}={v}")
            parts.append(f"for={'best' if result.select_best else 'worst'}")
            return ":".join(parts)

        if result.matched_langs:
            raw_tokens = [t.strip().lower() for t in result.matched_langs.split("|") if t.strip()]
            seen_t: set = set()
            unique: list[str] = []
            for t in raw_tokens:
                if t not in seen_t:
                    seen_t.add(t)
                    unique.append(t)
            parts.append(f"lang='{('|'.join(unique))}'")
            if stream:
                raw_codec = self._stream_codecs(stream)
                if raw_codec:
                    parts.append(f"codecs={raw_codec}")
                bw = self._bw_range(stream)
                if bw:
                    parts.append(bw)
            elif result.matched_codec:
                parts.append(f"codecs={result.matched_codec}")
            for k, v in result.extra.items():
                parts.append(f"{k}={v}")
            parts.append(f"for={'best' if result.select_best else 'worst'}")
            return ":".join(parts)

        if result.matched_codec:
            parts.append(f"codecs={result.matched_codec}")
        for k, v in result.extra.items():
            parts.append(f"{k}={v}")
        if parts:
            parts.append(f"for={'best' if result.select_best else 'worst'}")
            return ":".join(parts)

        return "best" if result.select_best else "worst"


def _nearest_by_res(streams: list, res: str):
    """Stream whose height (or width, for portrait sources) is closest to *res*."""
    try:
        target = int(res)
    except (ValueError, TypeError):
        return None
    if not streams:
        return None

    def _distance(s):
        h = stream_height(s)
        w = getattr(s, "width", 0) or 0
        return min(abs(h - target), abs(w - target)) if (h or w) else abs(target)

    return min(streams, key=_distance)


def _matches_res(s, res: str) -> bool:
    try:
        target = int(res)
    except (ValueError, TypeError):
        return False
    h = stream_height(s)
    w = getattr(s, "width", 0) or 0
    return h == target or w == target


def _matches_bitrate(s, bmin: int | None, bmax: int | None) -> bool:
    """bmin/bmax are kbps; stream.bitrate is bps."""
    kbps = _bitrate(s) // 1000
    if not kbps:
        return False
    if bmin is not None and kbps < bmin:
        return False
    if bmax is not None and kbps > bmax:
        return False
    return True


def _matches_codec(s, token: str) -> bool:
    """Prefix/substring match; unknown codec treated as matching."""
    if not token:
        return True
    
    normalized_token = token.lower()
    if normalized_token in {"dv", "dvh"} or normalized_token.startswith(DV_CODEC_PREFIXES):
        return _is_dv(s)
    
    raw = _codecs(s)
    if not raw:
        return True
    
    # Both sides also by codec family ("AAC" -> "mp4a", service "aac" -> "mp4a")
    stream_type = getattr(s, "type", "")
    wanted = {normalized_token, get_codec_token(normalized_token, stream_type).lower()}
    names = {raw, get_codec_token(raw, stream_type).lower()}
    return any(name.startswith(want) or want in name for want in wanted for name in names)


def _strip_lang_flag_affixes(tag: str) -> str:
    """Drop flag components from a language tag: "forced-ita" -> "ita", "eng-sdh" -> "eng"."""
    if not tag:
        return ""
    
    parts = [p for p in re.split(r"[-_]", tag.strip().lower()) if p]
    kept = [p for i, p in enumerate(parts) if p not in _LANG_FLAG_AFFIXES or (i == 0 and p == "hi")]
    if not kept:
        return tag.strip().lower()
    
    return "-".join(kept)


def _matches_lang(s, langs: str) -> bool:
    """
    Match lang tokens against stream.language AND stream.resolved_language.

    Supports:
    - pipe-separated tokens:  "ita|it"
    - space-separated tokens: "ita it"  (treated identically)
    - ISO 639-1 (it, en), ISO 639-2 (ita, eng), BCP-47/region tags (it-IT, en-US) and full language names (Italiano, English) on either side
    """
    tokens = [t.strip().lower() for t in re.split(r"[|\s]+", langs) if t.strip()]
    explicit_ad_mode = any(tok == AD or tok.endswith(f"_{AD}") for tok in tokens)
    is_ad = bool(getattr(s, "is_ad", False))
    is_def = bool(getattr(s, "default", False))
    sl = _language(s)
    rl = _resolved_language(s)
    sl_base = _strip_lang_flag_affixes(sl)
    rl_base = _strip_lang_flag_affixes(rl)
    sl_iso = canonical_iso639_2(sl_base) if sl_base else "und"
    rl_iso = canonical_iso639_2(rl_base) if rl_base else "und"

    for t in tokens:
        if t in ("default", f"default_{NORMAL}"):
            if is_def and not is_ad:
                return True
            continue
        if t == f"default_{AD}":
            if is_def and is_ad:
                return True
            continue
        if t in ("non-default", f"non-default_{NORMAL}"):
            if not is_def and not is_ad:
                return True
            continue
        if t == f"non-default_{AD}":
            if not is_def and is_ad:
                return True
            continue

        if t in AUDIO_WORDS:
            # "ad" / "normal" alone: the audio description / the main audio of every language
            if is_ad == (t == AD):
                return True
            continue

        if t.endswith(f"_{NORMAL}"):
            # "<lang>_normal" asks for the main audio of that language, never its description
            if is_ad:
                continue
            t = t[: -len(NORMAL) - 1]
        elif t.endswith("_ad"):
            # "<lang>_ad" asks for the audio description of that language
            if not is_ad:
                continue
            t = t[:-3]
        elif explicit_ad_mode and is_ad:
            continue
        
        if t == sl or t == rl:
            return True

        if "-" in t or "_" in t:
            # Region-qualified token (e.g. "en-au"): normalizing to base ISO
            # 639-2 would collapse every regional variant into one ("en-US"
            # and "en-AU" both -> "eng"), losing the distinction the token
            # is asking for. Compare canonical BCP-47 locales instead.
            t_locale = (resolve_locale(t) or t).replace("_", "-").lower()
            rl_locale = (resolve_locale(rl_base) or rl_base).replace("_", "-").lower() if rl_base else ""
            if rl_locale and t_locale == rl_locale:
                return True
            continue  # no base-language fallback for region-qualified tokens

        t_iso = canonical_iso639_2(t)
        if t_iso != "und" and (t_iso == sl_iso or t_iso == rl_iso):
            return True
    return False


def _matches_id(s, id_pattern: str) -> bool:
    sid = _stream_id(s)
    if not sid:
        return False
    try:
        return bool(re.search(id_pattern, sid))
    except re.error:
        return sid == id_pattern


def _collect_ids(streams: list) -> str | None:
    """Deduplicated real manifest IDs (synthetic vid: excluded)."""
    seen: set = set()
    ids: list[str] = []
    for s in streams:
        sid = _stream_id(s)
        if sid and sid not in seen:
            seen.add(sid)
            ids.append(sid)
    return "|".join(ids) if ids else None


def _actual_langs(streams: list) -> str:
    """Return pipe-separated ACTUAL language tags from the selected streams, preserving insertion order and deduplicating."""
    seen: dict = {}
    for s in streams:
        lang = (getattr(s, "language", "") or "und").lower()
        seen[lang] = True
    return "|".join(seen.keys())


def _subtitle_pref_score(s) -> tuple:
    """Higher is better: prefer forced, then cleaner/non-accessibility variants."""
    return (
        1 if bool(getattr(s, "forced", False)) else 0,
        1 if not bool(getattr(s, "is_cc", False)) else 0,
        1 if not bool(getattr(s, "is_sdh", False)) else 0,
        1 if not bool(getattr(s, "is_hi", False)) else 0,
        1 if bool(getattr(s, "default", False)) else 0,
        _bitrate(s),
    )


def _subtitle_lang_key(s) -> str:
    """Key used for grouping subtitle variants of the same language."""
    return _resolved_language(s) or _language(s) or "und"


def _subtitle_flags(s) -> set:
    """Return a set of flags for a subtitle stream, e.g. {"forced", "cc"}."""
    return SubFlags.from_stream(s).as_set()


def _canon_lang_token(token: str) -> str:
    """Canonicalise a language token for matching: lowercase, strip, remove region, etc."""
    t = (token or "").strip().lower().replace("_", "-")
    if not t:
        return ""
    
    if t in ("default", "non-default"):
        return t
    
    t = _strip_lang_flag_affixes(t) or t
    base = t.split("-", 1)[0]
    if len(base) == 3 and base.isalpha():
        # Naively truncating an ISO 639-2 code to its first two letters only
        # happens to work for some languages (ita->it, eng->en) but is wrong
        # for others (pol->po instead of pl, spa->sp instead of es) -- use
        # the real ISO 639-2 -> 639-1 mapping instead.
        return resolve_iso639_1(base) or base[:2]
    return base


def _parse_subtitle_lang_requests(langs: str) -> list[tuple[str, set]]:
    """Parse subtitle language requests into a list of (base_lang, flags) tuples; base_lang is "" for a token of flags only ("forced", "sdh", "normal"), which asks for every language."""
    requests: list[tuple[str, set]] = []
    seen: set = set()

    for raw in [t.strip().lower() for t in re.split(r"[|\s]+", langs or "") if t.strip()]:
        base_raw, flags = split_request(raw)
        if not base_raw and not flags:
            continue

        base = _canon_lang_token(base_raw) if base_raw else ""
        if base_raw and not base:
            continue

        key = (base, tuple(sorted(flags)))
        if key in seen:
            continue
        seen.add(key)
        requests.append((base, flags))

    return requests


def _subtitle_matches_request(s, base: str, req_flags: set) -> bool:
    """Check if a subtitle stream matches the requested base language ("" = any language) and flags."""
    if base and not _matches_lang(s, base):
        return False

    if not req_flags:
        return True

    return flags_satisfy(_subtitle_flags(s), req_flags)


def tag_matches_filter(raw: str, stream_type: str, language: str, forced: bool = False, cc: bool = False, sdh: bool = False, hi: bool = False) -> bool:
    """Whether a track known only by its language tag (an external one, or a closed caption inside the video) is asked for by a select_audio / select_subtitle value.

    It matches like a manifest stream does (ISO 639-1/2, locales, names: "spa" is "es-419"): any language of the filter, whichever its slot ("1ita|2eng" asks for both: there is no pool to choose among), and the flags of a token ("ita_forced") must be carried by the track.
    """
    value = (raw or "").strip()
    if not value or value.lower() == "all":
        return True
    
    if value.lower() == "false":
        return False

    if stream_type == "audio":
        # An audio track has no subtitle flags: "ita_ad" / "ad" / "normal" / "ita_normal" look at its description flag only
        clean, flags = split_lang_flags(language)
        track = SimpleNamespace(language=clean or language, resolved_language=clean or language, is_ad=AD in flags)
        return _matches_lang(track, "|".join(filter_language_order(value, stream_type, keep_words=True)))

    track = SimpleNamespace(language=language, resolved_language=language, forced=forced, is_cc=cc, is_sdh=sdh, is_hi=hi)
    requests = _parse_subtitle_lang_requests("|".join(filter_language_order(value, stream_type)))
    return any(_subtitle_matches_request(track, base, flags) for base, flags in requests)


def _pick_subtitles(subs: list, base: str, req_flags: set, used_ids: set) -> list:
    """The subtitles one request selects, marked selected and not already in *used_ids*.

    Flags with a language ("ita_forced"): the one best matching track. Flags alone ("forced", "normal"): the best matching
    track of every language. A plain language ("ita"): one best track per variant, so CC + Forced + SDH + plain come without
    duplicate copies. sdh and hi are interchangeable when matching, but the track that spells the requested flags wins.
    """
    pool = [s for s in subs if _subtitle_matches_request(s, base, req_flags)]
    if not pool:
        return []

    def group_of(s) -> object:
        if not req_flags:
            return _subtitle_variant_key(s)
        return "" if base else _subtitle_lang_key(s)

    groups: dict = {}
    for s in pool:
        groups.setdefault(group_of(s), []).append(s)

    picks: list = []
    for group in groups.values():
        pick = sorted(group, key=lambda t: (req_flags <= _subtitle_flags(t), _subtitle_pref_score(t)), reverse=True)[0]
        sid = _stream_id(pick) or id(pick)
        if sid in used_ids:
            continue
        used_ids.add(sid)
        pick.selected = True
        picks.append(pick)
    return picks


def _subtitle_variant_key(s) -> tuple[str, ...]:
    """Variant bucket used for plain language requests (no explicit flags)."""
    flags = _subtitle_flags(s)
    return tuple(f for f in FLAG_ORDER if f in flags)


def _normalize_filter_value(value, default: str) -> str:
    """Coerce a raw config/filter value to the string FilterSpec.parse() expects."""
    if value is None:
        return default
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class StreamSelector:
    def __init__(
        self,
        video_filter: str,
        audio_filter: str,
        subtitle_filter: str,
        formatter: BaseFormatter = None,
        prefer_h265: bool = False,
        prefer_hdr10: bool = False,
        prefer_drm: bool = False,
        require_drm: bool = False,
        minimum_video_height: int = 0,
        strict_no_match: bool = False,
        dv_auto: bool = True,
        mux_dtsx: bool = False,
        drop_clear_av: bool = False,
        dv_top_tier_tolerance: float | None = None,
        codec_priority: list[str] | None = None,
    ):
        raw_vf = _normalize_filter_value(video_filter, "best").strip()
        self._hybrid = raw_vf.lower() == "hybrid"
        self._vf = "best" if self._hybrid else raw_vf
        self._af = _normalize_filter_value(audio_filter, "best").strip()
        self._sf = _normalize_filter_value(subtitle_filter, "all").strip()
        self._formatter = formatter or StreamSelectorFormatter()
        self._prefer_h265 = prefer_h265
        self._prefer_hdr10 = prefer_hdr10
        self._prefer_drm = prefer_drm
        self._require_drm = require_drm
        self._minimum_video_height = minimum_video_height
        self._strict_no_match = strict_no_match
        self._dv_auto = dv_auto
        self._mux_dtsx = mux_dtsx
        self._drop_clear_av = drop_clear_av
        self._dv_top_tier_tolerance = dv_top_tier_tolerance
        self._codec_priority = [family for family in map(_codec_family, codec_priority or []) if family]
        self.no_match = False
        self.audio_picks: list = []  # the audio tracks apply() selected, in the order of the filter (its ";" groups one after the other)
        self._preferred_audio_groups: set[str] = set()

    def apply(self, streams: list) -> tuple[str, str, str]:
        """Mark stream.selected and return (sv, sa, ss) formatter strings."""
        if self._drop_clear_av:
            streams = self._strip_unencrypted_av(streams)

        muxable, dropped, kept_dtsx = [], 0, 0
        for s in streams:
            if _is_unmuxable_audio(s, self._mux_dtsx):
                dropped += 1
                continue

            muxable.append(s)
            if self._mux_dtsx and getattr(s, "type", "") == "audio" and "dtsx" in _codecs(s):
                kept_dtsx += 1

        if dropped:
            logger.info(f"StreamSelector: scartate {dropped} tracce audio non muxabili (DTS:X, sconosciuto a ffmpeg)")
        
        if kept_dtsx:
            logger.info(f"StreamSelector: mantenute {kept_dtsx} tracce audio DTS:X (mux_dtsx=True) -- richiede mkvmerge per il mux finale")

        pv = FilterSpec.parse(self._vf, "video")

        rv = self._select_video(muxable, pv)
        self._preferred_audio_groups = {
            getattr(s, "_hls_audio_group", "") for s in rv.streams if getattr(s, "_hls_audio_group", "")
        }

        ra = self._select_audio_groups(muxable, self._af)
        self.audio_picks = list(ra.streams)

        subtitle_slots = split_audio_slots(self._sf)
        if subtitle_slots is not None:
            rs = self._select_subtitle_slotted(muxable, subtitle_slots)
        else:
            ps = FilterSpec.parse(self._sf, "subtitle")
            rs = self._select_subtitle(muxable, ps)

        self.no_match = bool(rv.no_match or ra.no_match or rs.no_match)

        if self._hybrid:
            videos = [s for s in muxable if getattr(s, "type", "") == "video"]
            native_dv = next(
                (_native_dv_codec(s) for s in videos if getattr(s, "selected", False) and _native_dv_codec(s)),
                "",
            )
            if native_dv:
                logger.info(
                    f"StreamSelector hybrid: primary already carries Dolby Vision ({native_dv}), "
                    f"no companion needed"
                )
            elif not any(_is_dv(s) and not getattr(s, "selected", False) for s in videos):
                logger.warning("StreamSelector hybrid: no Dolby Vision stream available, falling back to plain best selection")
            else:
                self._mark_dv_companion(videos)
        elif self._dv_auto:
            videos = [s for s in muxable if getattr(s, "type", "") == "video"]
            native_dv = next(
                (_native_dv_codec(s) for s in videos if getattr(s, "selected", False) and _native_dv_codec(s)),
                "",
            )
            if native_dv:
                logger.info(
                    f"StreamSelector auto-dv: no companion needed, the selected video already carries "
                    f"Dolby Vision ({native_dv})"
                )
            else:
                # Only the RPU is extracted from the companion, so its resolution
                # and bitrate never reach the output: take the cheapest DV stream.
                self._mark_dv_companion(videos)

        sv = self._formatter.format(rv)
        sa = self._formatter.format(ra)
        ss = self._formatter.format(rs)

        logger.info(f"StreamSelector args -> video={sv!r}  audio={sa!r}  subtitle={ss!r}")
        return sv, sa, ss

    def _apply_default_filter(self, selected: list, spec: FilterSpec) -> list:
        """Filter selected streams by default flag if requested."""
        if spec.select_default is None:
            return selected
        if not selected:
            return selected

        filtered = [s for s in selected if bool(getattr(s, "default", False)) == spec.select_default]
        if filtered:
            logger.info(f"StreamSelector: applied default filter (select_default={spec.select_default}) -> {len(filtered)}/{len(selected)} streams")
            return filtered
        logger.info(f"StreamSelector: default filter (select_default={spec.select_default}) resulted in 0 streams, keeping original {len(selected)}")
        return selected

    @staticmethod
    def _drop_unsupported_video(videos: list) -> list:
        """Skip the video variants we do not want to deliver."""
        if not videos:
            return videos

        def unwanted(s) -> bool:
            codecs = (getattr(s, "codecs", "") or "").lower()
            return any(codecs.startswith(p) for p in _UNSUPPORTED_VIDEO_CODEC_PREFIXES)

        kept = [s for s in videos if not unwanted(s)]
        if kept and len(kept) != len(videos):
            dropped = [f"{stream_height(s)}p/{_codecs(s)}" for s in videos if unwanted(s)]
            logger.info(f"StreamSelector: dropped unsupported video variant(s): {', '.join(dropped)}")
        return kept or videos

    @staticmethod
    def _strip_unencrypted_av(streams: list) -> list:
        """Drop clear (unencrypted) video/audio streams when at least one is encrypted."""
        protectable = [s for s in streams if getattr(s, "type", "") in ("video", "audio")]
        if not protectable or not any(_is_encrypted(s) for s in protectable):
            return streams

        dropped = [s for s in protectable if not _is_encrypted(s)]
        if not dropped:
            return streams

        dropped_ids = {id(s) for s in dropped}
        kept = [s for s in streams if id(s) not in dropped_ids]
        labels = [f"{getattr(s, 'type', '?')} {stream_height(s) or _language(s) or ''}".strip() for s in dropped]
        logger.info(f"StreamSelector: dropped {len(dropped)} unencrypted audio/video stream(s) (likely ad break(s)): {', '.join(labels)}")
        return kept

    @staticmethod
    def _drop_rogue_top_tier(videos: list, tolerance: float) -> list:
        """Drop the top video tier when its height disagrees with the Dolby Vision one."""
        dv_heights = {stream_height(s) for s in videos if _is_dv(s) and stream_height(s)}
        heights = {stream_height(s) for s in videos if stream_height(s)}
        if not dv_heights or not heights:
            return videos

        top = max(heights)
        dv_top = max(dv_heights)
        if top == dv_top or abs(top - dv_top) > dv_top * tolerance:
            return videos

        dropped = [s for s in videos if stream_height(s) == top and not _is_dv(s)]
        if not dropped:
            return videos

        dropped_ids = {id(s) for s in dropped}
        kept = [s for s in videos if id(s) not in dropped_ids]
        logger.info(
            f"StreamSelector: dropped {len(dropped)} top-tier video rendition(s) at {top}p that disagree "
            f"with the Dolby Vision height(s) {sorted(dv_heights)}"
        )
        return kept or videos

    def _select_video(self, streams: list, spec: FilterSpec) -> SelectionResult:
        result = SelectionResult(select_best=spec.select_best, extra=dict(spec.extra))
        videos = [s for s in streams if getattr(s, "type", "") == "video"]
        videos = self._drop_unsupported_video(videos)
        codec_filter = (spec.codec or "").lower()
        explicit_dv_filter = codec_filter in {"dv", "dvh"} or codec_filter.startswith(DV_CODEC_PREFIXES)
        if self._dv_top_tier_tolerance is not None:
            videos = self._drop_rogue_top_tier(videos, self._dv_top_tier_tolerance)
        if not self._hybrid:
            if self._dv_auto and not explicit_dv_filter:
                non_dv = [s for s in videos if not _is_dv(s)]
                if non_dv:
                    videos = non_dv
        if self._hybrid:
            non_dv = [s for s in videos if not _is_dv(s)]
            if non_dv:
                videos = non_dv  # prefer an HDR base; an all-DV pool falls through and picks best DV directly
        logger.debug(f"Video available: {[f'{stream_height(s)}p/{_codecs(s)}' for s in videos]} | filter: id={spec.id} res={spec.res} codec={spec.codec} bitrate=[{spec.bitrate_min},{spec.bitrate_max}] all={spec.select_all} drop={spec.drop} default={spec.select_default}")

        if spec.drop or not videos:
            result.drop = True
            return result

        if spec.bitrate_min is not None or spec.bitrate_max is not None:
            pool = [s for s in videos if _matches_bitrate(s, spec.bitrate_min, spec.bitrate_max)]
            if pool:
                videos = pool
            else:
                logger.info(f"StreamSelector video: bitrate=[{spec.bitrate_min},{spec.bitrate_max}] — no match, ignoring range")

        if self._minimum_video_height:
            eligible = [s for s in videos if stream_height(s) >= self._minimum_video_height]
            if eligible:
                videos = eligible
                logger.info(
                    f"StreamSelector video: minimum height {self._minimum_video_height}p "
                    f"-> {len(videos)} eligible stream(s)"
                )
            else:
                logger.warning(
                    f"StreamSelector video: no stream meets minimum height "
                    f"{self._minimum_video_height}p"
                )
                result.drop = True
                return result

        if self._require_drm:
            encrypted = [s for s in videos if _is_encrypted(s)]
            if not encrypted:
                logger.warning("StreamSelector video: no encrypted DRM stream available")
                result.drop = True
                return result
            videos = encrypted
            logger.info("StreamSelector video: requiring encrypted DRM streams")

        if self._prefer_drm and not spec.select_all:
            encrypted = [s for s in videos if _is_encrypted(s)]
            if encrypted:
                videos = encrypted
                logger.info("StreamSelector video: preferring encrypted DRM streams")

        # Handle explicit "default" or "non-default" filter
        if spec.select_default is not None and not spec.res and not spec.codec and not spec.id and not spec.select_all:
            filtered = [s for s in videos if bool(getattr(s, "default", False)) == spec.select_default]
            if filtered:
                s = (_best if spec.select_best else _worst)(filtered)
                if s:
                    s.selected = True
                    result.streams = [s]
                    logger.info(f"StreamSelector video: selected stream with default={spec.select_default}")
                return result
            logger.info(f"StreamSelector video: no stream with default={spec.select_default}")
            result.drop = True

            if self._strict_no_match:
                result.no_match = True
            return result

        if spec.drop or not videos:
            result.drop = True
            return result

        if spec.select_all:
            for s in videos:
                s.selected = True
            result.streams = videos
            result.select_all = True
            return result

        if spec.id:
            pool = [s for s in videos if _matches_id(s, spec.id)]
            if pool:
                return self._mark_one_video(pool, _best if spec.select_best else _worst, result)
            
            logger.info(f"StreamSelector video: id={spec.id!r} — no match, relaxing")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        had_constraints = bool(spec.res or spec.codec)
        if spec.select_best and (self._prefer_h265 or self._prefer_hdr10 or self._codec_priority):
            pick_exact = self._best_with_preferences
        else:
            pick_exact = _best if spec.select_best else _worst
        pick_fallback = _best if spec.fallback_to_best else _worst

        if spec.res and spec.codec:
            pool = [s for s in videos if _matches_res(s, spec.res) and _matches_codec(s, spec.codec)]
            if pool:
                return self._mark_one_video(pool, pick_exact, result, spec.res, spec.codec)
            
            logger.info(f"StreamSelector video: res={spec.res}+codec={spec.codec} — no match, relaxing")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        if spec.codec:
            pool = [s for s in videos if _matches_codec(s, spec.codec)]
            if pool:
                result.select_best = spec.fallback_to_best
                return self._mark_one_video(pool, pick_fallback, result, codec=spec.codec)
            
            logger.info(f"StreamSelector video: codec={spec.codec} — no match, relaxing")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        if spec.res:
            pool = [s for s in videos if _matches_res(s, spec.res)]
            if pool:
                if spec.codec:
                    result.select_best = spec.fallback_to_best
                    return self._mark_one_video(pool, pick_fallback, result, spec.res)
                return self._mark_one_video(pool, pick_exact, result, spec.res)
            
            logger.info(f"StreamSelector video: res={spec.res} — no match, falling back")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        if spec.res and not spec.explicit_fallback:
            s = _nearest_by_res(videos, spec.res)
            if s:
                logger.info(f"StreamSelector video: res={spec.res} — no exact match, using nearest available ({stream_height(s)}p)")
        elif had_constraints:
            result.select_best = spec.fallback_to_best
            s = pick_fallback(videos)
        else:
            s = pick_exact(videos)

        if s:
            s.selected = True
            result.streams = [s]
            actual_h = stream_height(s)
            if had_constraints and actual_h:
                result.matched_res = str(actual_h)
        return result

    def _codec_rank(self, stream) -> int:
        """Position of the stream's codec family in the requested priority, higher is better; unlisted families rank last."""
        family = _codec_family(_codecs(stream))
        return len(self._codec_priority) - self._codec_priority.index(family) if family in self._codec_priority else 0

    def _best_with_preferences(self, streams: list):
        return max(
            streams,
            key=lambda stream: (
                int(self._prefer_hdr10 and _is_hdr10(stream)),
                int(self._prefer_h265 and _is_h265(stream)),
                stream_height(stream),
                self._codec_rank(stream),
                _bitrate(stream),
            ),
        ) if streams else None

    def _select_audio(self, streams: list, spec: FilterSpec) -> SelectionResult:
        result = SelectionResult(select_best=spec.select_best, extra=dict(spec.extra))
        audios = [s for s in streams if getattr(s, "type", "") == "audio"]
        logger.debug(f"Audio available: {[f'{_language(s)}({_resolved_language(s)})/{_codecs(s)}' for s in audios]} | filter: id={spec.id} lang={spec.langs} codec={spec.codec} bitrate=[{spec.bitrate_min},{spec.bitrate_max}] all={spec.select_all} drop={spec.drop} default={spec.select_default}")

        if spec.drop or not audios:
            result.drop = True
            return result

        if spec.bitrate_min is not None or spec.bitrate_max is not None:
            pool = [s for s in audios if _matches_bitrate(s, spec.bitrate_min, spec.bitrate_max)]
            if pool:
                audios = pool
            else:
                logger.info(f"StreamSelector audio: bitrate=[{spec.bitrate_min},{spec.bitrate_max}] — no match, ignoring range")

        if self._prefer_drm and not spec.select_all:
            encrypted = [s for s in audios if _is_encrypted(s)]
            if encrypted:
                audios = encrypted
                logger.info("StreamSelector audio: preferring encrypted DRM streams")

        # Handle explicit "default" or "non-default" filter
        if (
            spec.select_default is not None
            and not spec.langs
            and not spec.codec
            and not spec.id
            and not spec.select_all
        ):
            filtered = [s for s in audios if bool(getattr(s, "default", False)) == spec.select_default]
            if filtered:
                self._mark_best_per_lang(filtered, spec.select_best)
                selected = [s for s in filtered if s.selected]
                result.streams = selected
                result.matched_ids = _collect_ids(selected)
                logger.info(f"StreamSelector audio: selected {len(selected)} stream(s) with default={spec.select_default}")
                return result

            logger.info(f"StreamSelector audio: no stream(s) with default={spec.select_default}")
            result.drop = True
            if self._strict_no_match:
                result.no_match = True

            return result

        if spec.select_all and not spec.langs and not spec.codec and not spec.id:
            for s in audios:
                s.selected = True
            result.streams = audios
            result.select_all = True
            result.matched_ids = _collect_ids(audios)
            return result

        if spec.id:
            pool = [s for s in audios if _matches_id(s, spec.id)]
            if pool:
                self._mark_best_per_lang(pool, spec.select_best)
                selected = [s for s in pool if s.selected]
                result.streams = self._apply_default_filter(selected, spec)
                result.matched_ids = _collect_ids(result.streams)
                if spec.select_all:
                    result.select_all = True
                return result

            logger.info(f"StreamSelector audio: id={spec.id!r} — no match, relaxing")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        if spec.langs and spec.codec:
            pool = [s for s in audios if _matches_lang(s, spec.langs) and _matches_codec(s, spec.codec)]
            if pool:
                self._mark_best_per_lang(pool, spec.select_best, keep_ad_separate=_filter_wants_ad(spec.langs))
                selected = [s for s in pool if s.selected]
                result.streams = self._apply_default_filter(selected, spec)
                result.matched_langs = _actual_langs(result.streams) or spec.langs
                result.matched_codec = spec.codec
                result.matched_ids = _collect_ids(result.streams)
                if spec.select_all:
                    result.select_all = True
                return result

            logger.info(f"StreamSelector audio: lang={spec.langs!r}+codec={spec.codec} — no match, relaxing")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        if spec.codec:
            pool = [s for s in audios if _matches_codec(s, spec.codec)]
            if pool:
                if spec.langs:
                    logger.info(f"StreamSelector audio: lang={spec.langs!r} not found with codec={spec.codec}")

                # Use fallback strategy when falling back to codec-only selection
                use_best_per_lang = (
                    spec.select_best if not (spec.langs and not spec.fallback_to_best) else spec.fallback_to_best
                )
                self._mark_best_per_lang(pool, use_best_per_lang)
                selected = [s for s in pool if s.selected]
                result.streams = self._apply_default_filter(selected, spec)
                result.matched_codec = spec.codec
                result.matched_ids = _collect_ids(result.streams)
                if spec.select_all:
                    result.select_all = True
                return result

            logger.info(f"StreamSelector audio: codec={spec.codec} not available — dropping")
            result.drop = True
            if self._strict_no_match:
                result.no_match = True

            return result

        if spec.langs:
            pool = [s for s in audios if _matches_lang(s, spec.langs)]
            if pool:
                self._mark_best_per_lang(pool, spec.select_best, keep_ad_separate=_filter_wants_ad(spec.langs))
                selected = [s for s in pool if s.selected]
                result.streams = self._apply_default_filter(selected, spec)
                result.matched_langs = _actual_langs(result.streams) or spec.langs
                result.matched_ids = _collect_ids(result.streams)
                if spec.select_all:
                    result.select_all = True
                return result

            logger.info(f"StreamSelector audio: lang={spec.langs!r} — no match, falling back to best available")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

            self._mark_best_per_lang(audios, spec.select_best)
            selected = [s for s in audios if s.selected]
            result.streams = self._apply_default_filter(selected, spec)
            result.matched_ids = _collect_ids(result.streams)
            return result

        # No constraint: select best per lang across all available languages
        self._mark_best_per_lang(audios, spec.select_best)
        selected = [s for s in audios if s.selected]
        result.streams = self._apply_default_filter(selected, spec)
        result.matched_ids = _collect_ids(result.streams)
        return result

    def _select_audio_filter(self, streams: list, raw: str) -> SelectionResult:
        """One audio filter: exclusive-priority slots ("1ita|2eng") or a plain FilterSpec."""
        slots = split_audio_slots(raw)
        if slots is not None:
            return self._select_audio_slotted(streams, slots)
        return self._select_audio(streams, FilterSpec.parse(raw, "audio"))

    def _select_audio_groups(self, streams: list, raw: str) -> SelectionResult:
        """Audio filters separated by ";", each applied on its own and the picks added together: "ita|eng,AAC;ger,EAC3" takes ita and eng in AAC and ger in EAC3."""
        groups = split_filter_groups(raw)
        if len(groups) == 1:
            return self._select_audio_filter(streams, groups[0])

        audios = [s for s in streams if getattr(s, "type", "") == "audio"]
        picked: list = []
        codecs: set = set()
        no_match = False
        for group in groups:
            langs = "|".join(filter_language_groups(group, "audio"))
            # A group that names languages only looks at those: "ger,EAC3" never takes the EAC3 of another language
            pool = [s for s in audios if _matches_lang(s, langs)] if langs else audios
            if not pool:
                logger.info(f"StreamSelector audio group {group!r}: no track in lang={langs!r}")
                no_match = no_match or self._strict_no_match
                continue

            result = self._select_audio_filter(pool, group)
            if langs and not result.streams and not self._strict_no_match:
                # The language is there, only not in the requested codec: keep the language
                logger.info(f"StreamSelector audio group {group!r}: no match, taking the best track of lang={langs!r}")
                self._mark_best_per_lang(pool, True, keep_ad_separate=_filter_wants_ad(langs))
                result = SelectionResult(streams=[s for s in pool if s.selected])

            no_match = no_match or result.no_match
            codecs.add(result.matched_codec)
            picked += [s for s in result.streams if all(s is not p for p in picked)]
            logger.info(f"StreamSelector audio group {group!r}: {[f'{_language(s)}/{_codecs(s)}' for s in result.streams]}")

        combined = SelectionResult(streams=picked)
        if not picked:
            combined.drop = True
            combined.no_match = no_match
            return combined

        combined.matched_ids = _collect_ids(picked)
        combined.matched_langs = _actual_langs(picked) or None
        combined.matched_codec = codecs.pop() if len(codecs) == 1 else None
        combined.no_match = no_match and self._strict_no_match
        return combined

    def _select_audio_slotted(self, streams: list, slots: dict[int, str]) -> SelectionResult:
        """Exclusive-priority audio selection, e.g. select_audio="1ita|2eng"."""
        result = SelectionResult()
        audios = [s for s in streams if getattr(s, "type", "") == "audio"]
        logger.debug(f"Audio available: {[f'{_language(s)}({_resolved_language(s)})/{_codecs(s)}' for s in audios]} | audio slots: {slots}")

        if not audios:
            result.drop = True
            return result

        for slot_num in sorted(slots):
            langs = slots[slot_num]
            pool = [s for s in audios if _matches_lang(s, langs)]
            if not pool:
                logger.info(f"StreamSelector audio slot {slot_num} lang={langs!r} — no match, trying next slot")
                continue

            self._mark_best_per_lang(pool, True)
            selected = [s for s in pool if s.selected]
            result.streams = selected
            result.matched_langs = _actual_langs(selected) or langs
            result.matched_ids = _collect_ids(selected)
            logger.info(f"StreamSelector audio slot {slot_num} lang={langs!r} — matched {len(selected)} stream(s), ignoring lower-priority slots")
            return result

        logger.info(f"StreamSelector audio: no slot among {slots} matched — skipping whole download")
        result.drop = True
        result.no_match = True
        return result

    def _select_subtitle(self, streams: list, spec: FilterSpec) -> SelectionResult:
        result = SelectionResult(select_best=spec.select_best, extra=dict(spec.extra))
        subs = [
            s
            for s in streams
            if getattr(s, "type", "") == "subtitle"
            and (getattr(s, "playlist_url", None) or getattr(s, "segments", None))
        ]
        logger.debug(f"Subtitle available: {[f'{_language(s)}({_resolved_language(s)})' for s in subs]} | filter: id={spec.id} lang={spec.langs} all={spec.select_all} drop={spec.drop} default={spec.select_default}")

        if spec.drop or not subs:
            result.drop = True
            return result

        # Handle explicit "default" or "non-default" filter
        if spec.select_default is not None and not spec.langs and not spec.id and not spec.select_all:
            filtered = [s for s in subs if bool(getattr(s, "default", False)) == spec.select_default]
            if filtered:
                self._mark_best_subtitle_per_lang(filtered)
                selected = [s for s in filtered if s.selected]
                result.streams = selected
                result.matched_ids = _collect_ids(selected)
                result.select_all = len(selected) > 1
                logger.info(f"StreamSelector subtitle: selected {len(selected)} stream(s) with default={spec.select_default}")
                return result

            logger.info(f"StreamSelector subtitle: no stream(s) with default={spec.select_default}")
            result.drop = True
            if self._strict_no_match:
                result.no_match = True
            
            return result

        if spec.id:
            pool = [s for s in subs if _matches_id(s, spec.id)]
            if pool:
                for s in pool:
                    s.selected = True
                result.streams = self._apply_default_filter(pool, spec)
                result.matched_ids = _collect_ids(result.streams)
                result.select_all = True
                return result

            logger.info(f"StreamSelector subtitle: id={spec.id!r} — no match, relaxing")
            if self._strict_no_match:
                result.drop = True
                result.no_match = True
                return result

        if spec.select_all and not spec.langs:
            for s in subs:
                s.selected = True
            result.streams = self._apply_default_filter(subs, spec)
            result.select_all = True
            return result

        if spec.langs:
            requests = _parse_subtitle_lang_requests(spec.langs)
            selected: list = []
            used_ids: set = set()

            for base, req_flags in requests:
                selected += _pick_subtitles(subs, base, req_flags, used_ids)

            if selected:
                result.streams = self._apply_default_filter(selected, spec)
                result.matched_langs = _actual_langs(result.streams) or spec.langs
                result.matched_ids = _collect_ids(result.streams)
                result.select_all = len(result.streams) > 1
                return result

            logger.info(f"StreamSelector subtitle: lang={spec.langs!r} — no match, dropping")
            result.drop = True
            if self._strict_no_match:
                result.no_match = True
            
            return result

        for s in subs:
            s.selected = True
        result.streams = self._apply_default_filter(subs, spec)
        result.select_all = True
        return result

    def _select_subtitle_slotted(self, streams: list, slots: dict[int, str]) -> SelectionResult:
        """Exclusive-priority subtitle selection, e.g. select_subtitle="1ita|2eng"."""
        result = SelectionResult()
        subs = [
            s
            for s in streams
            if getattr(s, "type", "") == "subtitle"
            and (getattr(s, "playlist_url", None) or getattr(s, "segments", None))
        ]
        logger.debug(f"Subtitle available: {[f'{_language(s)}({_resolved_language(s)})' for s in subs]} | subtitle slots: {slots}")

        if not subs:
            result.drop = True
            return result

        for slot_num in sorted(slots):
            langs = slots[slot_num]
            requests = _parse_subtitle_lang_requests(langs)
            selected: list = []
            used_ids: set = set()

            for base, req_flags in requests:
                selected += _pick_subtitles(subs, base, req_flags, used_ids)

            if not selected:
                logger.info(f"StreamSelector subtitle slot {slot_num} lang={langs!r} — no match, trying next slot")
                continue

            result.streams = selected
            result.matched_langs = _actual_langs(selected) or langs
            result.matched_ids = _collect_ids(selected)
            result.select_all = len(selected) > 1
            logger.info(f"StreamSelector subtitle slot {slot_num} lang={langs!r} — matched {len(selected)} stream(s), ignoring lower-priority slots")
            return result

        logger.info(f"StreamSelector subtitle: no slot among {slots} matched — skipping whole download")
        result.drop = True
        result.no_match = True
        return result

    # ── Internal helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _mark_one_video(
        pool: list, pick_fn, result: SelectionResult, res: str | None = None, codec: str | None = None
    ) -> SelectionResult:
        """Pick one video stream and populate result."""
        s = pick_fn(pool)
        if s:
            s.selected = True
            result.streams = [s]
            result.matched_codec = codec
            if res is not None:
                actual_h = stream_height(s)
                result.matched_res = str(actual_h) if actual_h else res
            real_id = _stream_id(s)
            if real_id:
                result.matched_ids = real_id
        return result

    def _audio_rank_key(self, stream, best: bool = True) -> tuple[int, int]:
        """Rank audio streams by bitrate, breaking ties by preferring the HLS AUDIO group linked to the selected video."""
        stream_groups = set(getattr(stream, "_hls_group_ids", ()) or ())
        single_gid = getattr(stream, "_hls_group_id", "")
        if single_gid:
            stream_groups.add(single_gid)
        
        in_group = int(bool(self._preferred_audio_groups and (self._preferred_audio_groups & stream_groups)))
        return (_bitrate(stream), in_group if best else -in_group)

    def _mark_best_per_lang(self, streams: list, best: bool = True, *, keep_ad_separate: bool = False) -> None:
        by_lang: dict = {}
        for s in streams:
            lang_key = _language(s) or "und"
            key = (lang_key, bool(getattr(s, "is_ad", False))) if keep_ad_separate else lang_key
            by_lang.setdefault(key, []).append(s)

        for pool in by_lang.values():
            main = pool if keep_ad_separate else ([s for s in pool if not getattr(s, "is_ad", False)] or pool)
            (max if best else min)(main, key=lambda s: self._audio_rank_key(s, best)).selected = True

    @staticmethod
    def _mark_best_subtitle_per_lang(streams: list) -> None:
        seen: dict = {}
        for s in sorted(streams, key=_subtitle_pref_score, reverse=True):
            lang = _subtitle_lang_key(s)
            if lang not in seen:
                seen[lang] = True
                s.selected = True

    def _mark_dv_companion(self, video_streams: list, quality: str = "worst") -> None:
        """Find the cheapest unselected DV stream and mark it with dv_companion=True (RPU donor, not selected)."""

        dv_streams = [s for s in video_streams if _is_dv(s) and not getattr(s, "selected", False)]
        if not dv_streams:
            return

        sortable = [s for s in dv_streams if _bitrate(s)]
        pool = sortable or dv_streams
        companion = min(pool, key=_bitrate)

        companion.dv_companion = True
        companion.dv_companion_quality = quality
        logger.info(f"StreamSelector: marked DV companion {stream_height(companion)}p/{_codecs(companion)} (quality={quality!r})")

def _best(streams: list):
    """Best video stream by resolution/bitrate -- Dolby Vision wins outright if it objectively is the best."""
    if not streams:
        return None
    return max(streams, key=lambda stream: (stream_height(stream), _bitrate(stream)))


def _worst(streams: list):
    return min(streams, key=_bitrate) if streams else None
