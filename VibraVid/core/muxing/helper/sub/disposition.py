# 15.09.26

import logging
from dataclasses import dataclass

from VibraVid.core.utils.language import extract_lang_and_flags, resolve_iso639_1, track_title_and_iso_lang
from VibraVid.core.utils.subtitle_flags import SubFlags, flags_satisfy, split_lang_flags
from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)
SUBTITLE_TYPES = ("forced", "normal", "sdh")
_TYPE_ALIASES = {"cc": "sdh", "hi": "sdh", "full": "normal"}
_warned_unknown: set[str] = set()


@dataclass(frozen=True)
class SubtitleDispositionInfo:
    language: str
    forced: bool = False
    sdh: bool = False
    cc: bool = False
    hi: bool = False

    @classmethod
    def from_track(cls, track: dict) -> "SubtitleDispositionInfo":
        """From a muxer subtitle dict (``language`` plus the optional ``forced`` / ``sdh`` / ``cc`` / ``hi`` booleans)."""
        flags = SubFlags.from_track(track)
        return cls(language=track.get("language", ""), forced=flags.forced, sdh=flags.sdh, cc=flags.cc, hi=flags.hi)

    @property
    def is_forced(self) -> bool:
        return self.forced or "forced" in split_lang_flags(self.language)[1]

    @property
    def is_hearing_impaired(self) -> bool:
        """cc, sdh and hi all mean "for the deaf / hard of hearing" and share the muxer's single hearing_impaired disposition."""
        return self.sdh or self.cc or self.hi or bool(split_lang_flags(self.language)[1] & {"cc", "sdh", "hi"})

    @property
    def kind(self) -> str:
        """``forced``, ``sdh`` (also CC/HI) or ``normal``: the type PROCESS.default_subtitle_type names."""
        if self.is_forced:
            return "forced"
        return "sdh" if self.is_hearing_impaired else "normal"


def parse_default_subtitle_types(value) -> tuple[list[str], list[str]]:
    """(valid types in order, unknown words) from a string ("forced", "normal,sdh") or a list."""
    if value is None:
        return [], []
    items = value if isinstance(value, (list, tuple)) else str(value).replace("|", ",").split(",")
    types: list[str] = []
    unknown: list[str] = []
    for item in items:
        word = str(item).strip().lower()
        if not word:
            continue
        kind = _TYPE_ALIASES.get(word, word)
        if kind in SUBTITLE_TYPES:
            if kind not in types:
                types.append(kind)
        else:
            unknown.append(str(item))
    return types, unknown


def get_configured_default_subtitle_types() -> list[str]:
    """PROCESS.default_subtitle_type as an ordered list of forced / normal / sdh (empty when unset); unknown words are ignored with one warning."""
    types, unknown = parse_default_subtitle_types(config_manager.config.get("PROCESS", "default_subtitle_type", default=None))
    for word in unknown:
        if word not in _warned_unknown:
            _warned_unknown.add(word)
            logger.warning(f"PROCESS.default_subtitle_type: {word!r} is not a subtitle type (forced, normal, sdh), ignoring it")
    return types


def default_audio_language(audio_tracks) -> str:
    """ISO 639-2 language of the default (first) audio track, "" without audio: a forced subtitle can only be default next to it."""
    return track_title_and_iso_lang(audio_tracks[0])[1] if audio_tracks else ""


def get_configured_disposition_language() -> str:
    """PROCESS.subtitle_disposition_language, normalized to a single string (config can return a list)."""
    val = config_manager.config.get("PROCESS", "subtitle_disposition_language")
    if isinstance(val, list):
        val = val[0] if val else ""
    return val or ""


def _same_language(subtitle_lang_raw: str, other_raw: str) -> bool:
    """Same base language (``it-it_forced`` and ``ita`` match), flags ignored."""
    if not subtitle_lang_raw or not other_raw:
        return False
    sub_base, _ = extract_lang_and_flags(subtitle_lang_raw)
    other_base, _ = extract_lang_and_flags(other_raw)
    sub_iso2 = resolve_iso639_1(sub_base) or sub_base.split("-")[0].lower()
    other_iso2 = resolve_iso639_1(other_base) or other_base.split("-")[0].lower()
    return bool(sub_iso2) and sub_iso2 == other_iso2


def disposition_lang_matches(subtitle_lang_raw: str, config_lang_raw: str, track_info: dict | None = None) -> bool:
    if not subtitle_lang_raw or not config_lang_raw:
        return False

    sub_base, sub_flags = extract_lang_and_flags(subtitle_lang_raw, track_info)
    cfg_base, cfg_flags = extract_lang_and_flags(config_lang_raw)

    sub_iso2 = resolve_iso639_1(sub_base) or sub_base.split("-")[0].lower()
    cfg_iso2 = resolve_iso639_1(cfg_base) or cfg_base.split("-")[0].lower()
    if not sub_iso2 or sub_iso2 != cfg_iso2:
        return False

    return flags_satisfy(sub_flags, cfg_flags)


def _first_language_match(tracks: list[SubtitleDispositionInfo], config_lang: str) -> int | None:
    for idx, t in enumerate(tracks):
        if disposition_lang_matches(t.language, config_lang, {"forced": t.forced, "sdh": t.sdh, "cc": t.cc, "hi": t.hi}):
            return idx
    return None


def find_default_subtitle(
    tracks: list[SubtitleDispositionInfo],
    config_lang_raw: str = "",
    types: list[str] | None = None,
    audio_lang: str = "",
) -> int | None:
    """Index of the subtitle that gets the default flag, or None."""
    config_lang = (config_lang_raw or "").lower().strip()
    if types is None:
        types = get_configured_default_subtitle_types()

    if not types:
        return _first_language_match(tracks, config_lang) if config_lang else None

    if config_lang:
        candidates = [(idx, t) for idx, t in enumerate(tracks) if _same_language(t.language, config_lang)]
        fallback = _first_language_match(tracks, config_lang)
        if fallback is None and candidates:
            fallback = candidates[0][0]
    else:
        candidates = [(idx, t) for idx, t in enumerate(tracks) if not t.is_forced or _same_language(t.language, audio_lang)]
        fallback = None

    for kind in types:
        for idx, t in candidates:
            if t.kind == kind:
                return idx
    return fallback


def build_subtitle_disposition_args(
    tracks: list[SubtitleDispositionInfo],
    config_lang_raw: str = "",
    types: list[str] | None = None,
    audio_lang: str = "",
) -> list[str]:
    """Build the -disposition:s:N ffmpeg args for a set of subtitle tracks.

    Passo 1: reset every subtitle disposition to 0.
    Passo 2: auto-flags (forced / hearing_impaired) from explicit booleans + language-suffix fallback ("_forced" -> forced, "_cc"/"_sdh" -> hearing_impaired).
    Passo 3: the default track (see find_default_subtitle: PROCESS.default_subtitle_type, then PROCESS.subtitle_disposition_language), which overwrites the disposition of that track.
    """
    if types is None:
        types = get_configured_default_subtitle_types()
    args: list[str] = []

    for idx in range(len(tracks)):
        args += [f"-disposition:s:{idx}", "0"]

    for idx, t in enumerate(tracks):
        if t.is_forced or t.is_hearing_impaired:
            disp_parts = []
            if t.is_forced:
                disp_parts.append("forced")
            if t.is_hearing_impaired:
                disp_parts.append("hearing_impaired")
            args += [f"-disposition:s:{idx}", "+".join(disp_parts)]

    default_idx = find_default_subtitle(tracks, config_lang_raw, types, audio_lang)
    if default_idx is not None:
        disp = "default"
        if types:
            # The chosen track keeps its own flags next to the default one.
            chosen = tracks[default_idx]
            if chosen.is_forced:
                disp += "+forced"
            if chosen.is_hearing_impaired:
                disp += "+hearing_impaired"
        else:
            config_lang = config_lang_raw.lower().strip()
            if "forced" in split_lang_flags(config_lang)[1]:
                disp += "+forced"
            if split_lang_flags(config_lang)[1] & {"cc", "sdh", "hi"}:
                disp += "+hearing_impaired"
        args += [f"-disposition:s:{default_idx}", disp]

    return args
