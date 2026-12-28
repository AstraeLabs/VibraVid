# 29.11.26

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.codec import is_codec_name
from VibraVid.core.utils.selector import split_filter_groups
from VibraVid.core.utils.subtitle_flags import AD, NORMAL, split_request
from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)
_NATIVE_KEYS = {"r", "res", "l", "lang", "langs", "c", "codec", "codecs", "i", "id", "b", "bitrate", "f", "for"}
_BITRATE_RE = re.compile(r"^\d*-?\d*$")
_PROCESS_ONLY = {"progress_mode", "progress_interval"}


class RunPlanError(ValueError):
    """Every problem found in a run's options, one per line."""
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


def _normalize_lang_group(group: str) -> str:
    """One ";" group of a -sa / -ss value: "it,en" -> "it|en"; a codec after the last comma stays one ("ita|eng,AAC")."""
    langs, comma, last = group.rpartition(",")
    codec = last.strip() if comma and is_codec_name(last) else ""
    tokens = [t for t in re.split(r"[,|\s]+", langs if codec else group) if t]
    return f"{'|'.join(tokens)},{codec}" if codec else "|".join(tokens)


def normalize_lang_list(spec: str) -> str:
    """Accept comma-separated plain language lists ("it,en") as the "it|en" the track filters expect, keeping the codecs and the ";" groups ("ita,EAC3;ita,AAC")."""
    spec = str(spec)
    return spec if any(c in spec for c in "=:") else ";".join(_normalize_lang_group(group) for group in split_filter_groups(spec))


def _words_problem(kind: str, text: str) -> str | None:
    """A token that can match nothing: -ss "normal" (a subtitle without flags) with forced / cc / sdh / hi, -sa "normal" (the main audio) with "ad"."""
    for token in re.split(r"[|\s,;:]+", text):
        token = token.rsplit("=", 1)[-1].lstrip("0123456789")  # "l=ita_normal", the slot number of "1ita_normal"
        if kind == "subtitle":
            flags = split_request(token)[1]
            if NORMAL in flags and len(flags) > 1:
                return f"{token!r}: normal is a subtitle without flags, it can't go with {', '.join(sorted(flags - {NORMAL}))}"
        elif NORMAL in token.lower().split("_") and AD in token.lower().split("_"):
            return f"{token!r}: normal is the main audio, it can't go with ad (the audio description)"
    return None


def _filter_problem(kind: str) -> Callable[[Any], str | None]:
    """Validator for a -sv/-sa/-ss value: the native key=value form must use known keys and sane values."""
    def check(value: Any) -> str | None:
        text = str(value).strip()
        if kind in ("audio", "subtitle") and (problem := _words_problem(kind, text)):
            return problem
        if "=" not in text:
            return None
        for seg in text.split(":"):
            if not seg.strip():
                continue
            if "=" not in seg:
                return f"'{seg}' in {text!r} is not key=value"
            key, val = (part.strip().strip("'\"") for part in seg.split("=", 1))
            if key not in _NATIVE_KEYS:
                return f"unknown key {key!r} in {text!r} (keys: r, l, c, i, b, f)"
            if key in ("r", "res") and not val.isdigit():
                return f"r={val} in {text!r} is not a height in pixels (e.g. r=1080)"
            if key in ("b", "bitrate") and (not val or not _BITRATE_RE.match(val)):
                return f"b={val} in {text!r} is not a kbps range (e.g. b=1000-8000, b=-8000)"
            if key in ("f", "for") and val.lower() not in ("best", "worst", "all"):
                return f"f={val} in {text!r} must be best, worst or all"
        if kind != "video" and any(seg.split("=", 1)[0].strip() in ("r", "res", "b", "bitrate") for seg in text.split(":") if "=" in seg):
            return f"{text!r}: r= and b= only apply to video (-sv)"
        return None

    return check


def _quality_list_problem(value: Any) -> str | None:
    from VibraVid.core.utils.quality import parse_quality_list

    try:
        parse_quality_list(value)
    except ValueError as exc:
        return str(exc)
    return None


def _non_negative(value: Any) -> str | None:
    try:
        return None if float(value) >= 0 else f"{value} is negative"
    except (TypeError, ValueError):
        return f"{value!r} is not a number"


def _positive(value: Any) -> str | None:
    try:
        return None if float(value) > 0 else f"{value} must be greater than 0"
    except (TypeError, ValueError):
        return f"{value!r} is not a number"


def _one_of(*choices: str) -> Callable[[Any], str | None]:
    def check(value: Any) -> str | None:
        return None if str(value) in choices else f"{value!r} must be one of {', '.join(choices)}"

    return check


def _extension(value: Any) -> str:
    return str(value).strip().lstrip(".").lower()


def _extension_problem(value: Any) -> str | None:
    return None if re.fullmatch(r"[a-z0-9]{2,4}", str(value)) else f"{value!r} is not a container extension (mkv, mp4)"


def _metadata_problem(value: Any) -> str | None:
    from VibraVid.services._base.metadata import PROVIDERS

    unknown = [t for t in re.split(r"[,|;\s]+", str(value).lower()) if t and t not in PROVIDERS]
    return f"unknown provider(s) {', '.join(unknown)} (valid: {', '.join(PROVIDERS)})" if unknown else None


def _vpn_problem(value: Any) -> str | None:
    from VibraVid.vpn import spec_problem

    return spec_problem(value)


def _bool_text(value: Any) -> bool:
    return value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "yes", "on")


def _parse_cdm(value: Any) -> Any:
    from VibraVid.setup.device_install import parse_cdm_cli

    return parse_cdm_cli(value if isinstance(value, list) else [value])


def _cdm_problem(value: Any) -> str | None:
    from VibraVid.setup.device_install import CLI_ORIGIN, validate_cdm_settings

    problems = [p for p in validate_cdm_settings(value) if f"in {CLI_ORIGIN}" in p]
    return "; ".join(problems) or None


@dataclass(frozen=True)
class Option:
    dest: str
    flag: str = ""                              # the flag to_argv writes; "" = not a CLI option (GUI/TUI only)
    config: tuple[str, str] | None = None       # (section, key) overridden for the run
    context: str | None = None                  # context_tracker field
    switch: bool = False                        # a flag without a value (store_true / store_const True)
    off_flag: str = ""                          # the flag written for False (e.g. --no-sidecars)
    values_flags: dict = field(default_factory=dict)  # value -> flag, for options set by several flags (progress)
    repeat: bool = False                        # one "flag value" pair per list item (--cdm)
    normalize: Callable[[Any], Any] | None = None
    validate: Callable[[Any], str | None] | None = None
    context_default: Any = None                 # what the CLI writes to the context field when the option is not given

    def argv(self, value: Any) -> list[str]:
        if not self.flag and not self.values_flags:
            return []
        if self.values_flags:
            flag = self.values_flags.get(value)
            return [flag] if flag else []
        if self.switch:
            return [self.flag] if value is True else []
        if isinstance(value, bool):
            if self.off_flag:
                return [self.flag] if value else [self.off_flag]
            return [self.flag, "true" if value else "false"]  # --close-console true|false
        if value == "":
            return [self.flag]  # --export with no file: the default path
        if self.repeat and isinstance(value, (list, tuple)):
            out: list[str] = []
            for item in value:
                out += [self.flag, item if isinstance(item, str) else _json(item)]
            return out
        return [self.flag, str(value)]


def _json(value: Any) -> str:
    import json

    return json.dumps(value, separators=(",", ":"))


OPTIONS: tuple[Option, ...] = (
    # track selection
    Option("video", "-sv", config=("DOWNLOAD", "select_video"), validate=_filter_problem("video")),
    Option("audio", "-sa", config=("DOWNLOAD", "select_audio"), normalize=normalize_lang_list, validate=_filter_problem("audio")),
    Option("subtitle", "-ss", config=("DOWNLOAD", "select_subtitle"), normalize=normalize_lang_list, validate=_filter_problem("subtitle")),
    Option("skip_no_match", "--skip-no-match", context="skip_no_match", switch=True, context_default=False),
    Option("extra_video", "--extra-video", context="extra_video", validate=_quality_list_problem),
    # output / network
    Option("extension", "--extension", config=("PROCESS", "extension"), normalize=_extension, validate=_extension_problem),
    Option("use_proxy", "--use_proxy", config=("REQUESTS", "use_proxy"), switch=True),
    Option("proxy_scope", "--proxy-scope", config=("REQUESTS", "proxy_scope"), validate=_one_of("scrap", "down", "scrap+down")),
    Option("vpn", "--vpn", config=("VPN", "node"), normalize=lambda v: str(v).strip(), validate=_vpn_problem),
    Option("use_curl_cffi", "--use-curl-cffi", config=("DOWNLOAD", "use_curl_cffi_segments"), switch=True),
    Option("max_speed_mbps", "--max-speed", config=("DOWNLOAD", "max_speed_mbps"), normalize=float, validate=_non_negative),
    Option("delay", "--delay", config=("DOWNLOAD", "delay_after_download"), normalize=int, validate=_non_negative),
    Option("http_version", "--http-version", context="http_version", validate=_one_of("1.1", "2", "3")),
    Option("close_console", "--close-console", config=("DEFAULT", "close_console"), normalize=_bool_text),
    # DRM
    Option("cdm", "--cdm", context="cdm_override", repeat=True, normalize=_parse_cdm, validate=_cdm_problem),
    Option("bypass_vault_cache", "--no-vault-cache", context="bypass_vault_cache", switch=True),
    Option("skip_decrypt", "--no-decrypt", context="skip_decrypt", switch=True, context_default=False),
    Option("log_decryptor_output", "--log-decryptor-output", context="log_engine_output", switch=True),
    Option("abc", "--abc", context="anonymize_keys", switch=True, context_default=False),
    # pipeline switches
    Option("no_livemux", "--no-livemux", context="no_livemux", switch=True, context_default=False),
    Option("force_livemux", "--livemux", context="force_livemux", switch=True, context_default=False),
    Option("no_live_decrypt", "--no-live-decrypt", context="no_live_decrypt", switch=True, context_default=False),
    Option("no_concurrent", "--no-concurrent", context="no_concurrent", switch=True, context_default=False),
    # sidecars / metadata
    Option("write_sidecars", "--sidecars", config=("DOWNLOAD", "write_sidecars"), off_flag="--no-sidecars"),
    Option("metadata_provider", "--metadata-provider", config=("DEFAULT", "metadata_provider"), validate=_metadata_problem),
    # progress (applied to DownloadBarManager, process-wide)
    Option("progress_mode", values_flags={"lines": "--plain-progress", "none": "--no-progress"}, validate=_one_of("bars", "lines", "none")),
    Option("progress_interval", "--progress-interval", normalize=float, validate=_positive),
    # resolve / export
    Option("resolve_only", "--resolve-only", context="resolve_only", switch=True, context_default=False),
    Option("skip_download", "--skip-download", context="skip_download", switch=True, context_default=False),
    Option("export_file", "--export", context="export_file"),
    Option("export_minimal", "--export-minimal", context="export_minimal", switch=True, context_default=False),
    Option("export_keys", "--export-keys", context="export_keys"),
    # GUI / TUI choices (no CLI flag: the CLI expresses them through -sa / -sv / DOWNLOAD.auto_select)
    Option("audio_filter", context="audio_filter"),
    Option("strict_audio", context="strict_audio", switch=True, context_default=False),
    Option("video_quality", context="video_quality"),
    Option("manual_tracks", context="manual_tracks", switch=True),
    Option("strm", context="strm"),
    Option("exact_episode", context="exact_episode", switch=True),
)
OPTIONS_BY_DEST: dict[str, Option] = {o.dest: o for o in OPTIONS}


def flag_for(dest: str) -> str | None:
    """The CLI flag of a RunPlan option, or None when *dest* is not one."""
    option = OPTIONS_BY_DEST.get(dest)
    return (option.flag or None) if option else None


@dataclass(frozen=True)
class RunPlan:
    """The options of one run that were actually given (``values``), already normalized."""
    values: dict[str, Any] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    from_cli: bool = False

    @classmethod
    def _build(cls, raw: dict[str, Any], from_cli: bool) -> "RunPlan":
        values: dict[str, Any] = {}
        errors: list[str] = []
        for dest, value in raw.items():
            option = OPTIONS_BY_DEST.get(dest)
            if option is None:
                errors.append(f"{dest}: not a download option")
                continue
            if value is None or (from_cli and option.switch and value is False and not option.off_flag):
                continue
            try:
                value = option.normalize(value) if option.normalize else value
            except (TypeError, ValueError) as exc:
                errors.append(f"{_label(option)}: {exc}")
                continue
            if value is None:
                continue
            values[dest] = value
        return cls(values=values, errors=tuple(errors), from_cli=from_cli)

    @classmethod
    def from_args(cls, args) -> "RunPlan":
        """The options an argparse namespace carries (flags not given stay out)."""
        return cls._build({o.dest: getattr(args, o.dest, None) for o in OPTIONS if o.flag or o.values_flags}, from_cli=True)

    @classmethod
    def from_mapping(cls, values: dict[str, Any] | None) -> "RunPlan":
        """Options from a GUI/TUI form or a stored job: keys are the dest names of OPTIONS."""
        return cls._build(dict(values or {}), from_cli=False)

    def get(self, dest: str, default: Any = None) -> Any:
        return self.values.get(dest, default)

    def merged(self, **values: Any) -> "RunPlan":
        """A copy with *values* added (None removes nothing: it is just ignored)."""
        extra = RunPlan.from_mapping(values)
        return RunPlan(values={**self.values, **extra.values}, errors=self.errors + extra.errors, from_cli=self.from_cli)

    def problems(self) -> list[str]:
        problems = list(self.errors)
        for dest, value in self.values.items():
            option = OPTIONS_BY_DEST[dest]
            if option.validate is None:
                continue
            try:
                problem = option.validate(value)
            except Exception as exc:  # a validator must never crash the run
                logger.debug(f"RunPlan validator for {dest} failed: {exc!r}")
                problem = None
            if problem:
                problems.append(f"{_label(option)}: {problem}")
        return problems

    def check(self) -> "RunPlan":
        """Raise one RunPlanError with every problem, else return self."""
        problems = self.problems()
        if problems:
            raise RunPlanError(problems)
        return self

    def _context_values(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for option in OPTIONS:
            if not option.context:
                continue
            if option.dest in self.values:
                out[option.context] = self.values[option.dest]
            elif self.from_cli and (option.flag or option.values_flags):
                out[option.context] = option.context_default
        return out

    def _config_values(self) -> dict[tuple[str, str], Any]:
        return {OPTIONS_BY_DEST[d].config: v for d, v in self.values.items() if OPTIONS_BY_DEST[d].config}

    def apply_config_for_process(self) -> None:
        """Only the config.toml part of :meth:`apply_for_process`."""
        for (section, key), value in self._config_values().items():
            config_manager.config.set_run_override(section, key, value)

    def apply_for_process(self) -> None:
        """Apply the plan for the rest of this process (the CLI: one run per process). Nothing is saved."""
        self.apply_config_for_process()
        for attr, value in self._context_values().items():
            setattr(context_tracker, attr, value)
        if "progress_mode" in self.values or "progress_interval" in self.values:
            from VibraVid.core.ui.bar_manager import DownloadBarManager

            DownloadBarManager.configure(self.values.get("progress_mode"), self.values.get("progress_interval"))

    @contextmanager
    def apply(self) -> Iterator["RunPlan"]:
        """Apply the plan to this thread's download and restore what was there before."""
        shared = sorted(d for d in self.values if OPTIONS_BY_DEST[d].config or d in _PROCESS_ONLY)
        if shared:
            raise RunPlanError([f"{', '.join(shared)}: can only be set for the whole process (CLI), not for one download"])

        context_values = self._context_values()
        previous = {attr: getattr(context_tracker, attr, None) for attr in context_values}
        try:
            for attr, value in context_values.items():
                setattr(context_tracker, attr, value)
            yield self
        finally:
            for attr, value in previous.items():
                try:
                    setattr(context_tracker, attr, value)
                except Exception:
                    logger.debug(f"RunPlan: could not restore context_tracker.{attr}", exc_info=True)

    def to_argv(self) -> list[str]:
        """The options as CLI flags, in table order (GUI/TUI-only options have no flag and are left out)."""
        argv: list[str] = []
        for option in OPTIONS:
            if option.dest in self.values:
                argv += option.argv(self.values[option.dest])
        return argv


def _label(option: Option) -> str:
    return option.flag or next(iter(option.values_flags.values()), "") or option.dest
