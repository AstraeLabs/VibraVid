# 29.11.26

import re
import subprocess
from collections.abc import Sequence
from typing import Any

REASON_LINES = 3
REASON_LINE_CHARS = 200
PATH_CHARS = 60
_SECRET_FLAGS = {"--key", "--keys", "-decryption_key", "-key"}
_LINE_PREFIX = re.compile(r"^(?:\[[^\]]+ @ (?:0x)?[0-9a-fA-F]+\]\s*|\[\d{4}/\d{2}/\d{2}[^\]]*\]\s*)")
_PROFILE_LINE = re.compile(r"^\s*\[profile\]")
_NOISE_LINE = re.compile(
    r"^(?:(?:ffmpeg|ffprobe) version \S+.*|\S+ v\d+(?:\.\d+)+ \('[^']*'\)(?: \d+-bit)?"
    r"|Error opening (?:input|output) files: .*|Conversion failed!?"
    r"|(?:Input|Output) #\d+, .*|Stream mapping:|Press \[q\] .*"
    r"|(?:frame|size)=.*\btime=.*|video:\S+ audio:\S+ .*)$",
    re.IGNORECASE,
)
_OPENING_FILE = re.compile(r"^Error opening (?:input|output) file (?P<path>.+?)\.?$")
_QUOTED_PATH = re.compile(r"""(?P<q>['"])(?P<path>(?:[A-Za-z]:[\\/]|\\\\|/)[^'"]+)(?P=q)""")
_FFMPEG_PATH = re.compile(
    r"^(?P<head>Error opening (?:input|output)(?: file)? )(?P<path>(?:[A-Za-z]:[\\/]|\\\\|/).+?)(?P<tail>\.?|: [^:\\/]+)$"
)
_NTSTATUS_NAMES = {
    0x80000003: "breakpoint",
    0xC0000005: "access violation",
    0xC0000017: "out of memory",
    0xC000001D: "illegal instruction",
    0xC0000094: "division by zero",
    0xC00000FD: "stack overflow",
    0xC0000135: "missing DLL",
    0xC0000139: "missing DLL entry point",
    0xC000013A: "interrupted",
    0xC0000142: "DLL init failed",
    0xC0000374: "heap corruption",
    0xC0000409: "stack buffer overrun",
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return "\n".join(str(v) for v in value)
    return str(value)


def _short_path(path: str) -> str:
    """``...\\folder\\file.mp4`` for a long absolute path (the full one is in the log)."""
    if len(path) <= PATH_CHARS:
        return path
    sep = "\\" if "\\" in path else "/"
    parts = [p for p in re.split(r"[\\/]", path) if p]
    return f"...{sep}{sep.join(parts[-2:])}"


def _shorten_paths(line: str) -> str:
    line = _QUOTED_PATH.sub(lambda m: f"{m['q']}{_short_path(m['path'])}{m['q']}", line)
    return _FFMPEG_PATH.sub(lambda m: f"{m['head']}{_short_path(m['path'])}{m['tail']}", line)


def _reason_lines(output: Any) -> list[str]:
    lines: list[str] = []
    for raw in _text(output).splitlines():
        if not raw.strip() or _PROFILE_LINE.match(raw):
            continue
        line = _shorten_paths(_LINE_PREFIX.sub("", raw.strip()))
        if line and (not raw[0].isspace() or not lines):  # indented lines are details (ffmpeg stream info, tracebacks)
            lines.append(line)

    useful = [line for line in lines if not _NOISE_LINE.match(line)]
    useful = [
        line for line in useful
        if not ((m := _OPENING_FILE.match(line)) and any(m.group("path") in other for other in useful if other != line))
    ]
    deduped: list[str] = []
    for line in useful:
        if line.lower() not in (d.lower() for d in deduped):
            deduped.append(line)
    return deduped or lines


def tool_reason(*outputs: Any) -> str:
    """The last REASON_LINES lines that say something, from the first output that has any, as one line."""
    half = REASON_LINE_CHARS // 2
    for output in outputs:
        lines = _reason_lines(output)
        if lines:
            return "; ".join(
                line if len(line) <= REASON_LINE_CHARS else f"{line[:half]} ... {line[-half:]}"
                for line in lines[-REASON_LINES:]
            )
    return ""


def exit_text(code: int | None) -> str:
    """``exit 0xC0000005, access violation`` or ``signal 9`` or ``exit 1``."""
    if code is None:
        return "no exit code"
    if -64 <= code < 0:
        return f"signal {-code}"  # POSIX: killed by a signal (Windows never reports a negative code)
    unsigned = code & 0xFFFFFFFF
    if unsigned in _NTSTATUS_NAMES or 0xC0000000 <= unsigned <= 0xC000FFFF:
        name = _NTSTATUS_NAMES.get(unsigned)
        return f"exit 0x{unsigned:08X}" + (f", {name}" if name else "")
    if code < 0 or unsigned >= 0x80000000:
        return f"exit {unsigned - 0x100000000 if unsigned >= 0x80000000 else code}"
    return f"exit {code}"


def redact_command(cmd: Sequence[Any] | str) -> str:
    """The command as one line with the value after --key/--keys (and any KID:KEY pair) hidden."""
    if isinstance(cmd, (str, bytes)):
        tokens = _text(cmd).split()
    else:
        tokens = [str(t) for t in cmd]
    
    out: list[str] = []
    hide_next = False
    for token in tokens:
        if hide_next:
            out.append("<redacted>")
            hide_next = False
            continue
        if token in _SECRET_FLAGS:
            out.append(token)
            hide_next = True
            continue
        out.append(re.sub(r"\b[0-9a-fA-F]{32}:[0-9a-fA-F]{32}\b", "<redacted>", token))
    return " ".join(out)


def format_tool_failure(tool: str, returncode: int | None, stdout: Any = None, stderr: Any = None) -> str:
    """``<tool> failed (<exit>): <reason>``, the line a user sees."""
    reason = tool_reason(stderr, stdout)
    return f"{tool} failed ({exit_text(returncode)}){f': {reason}' if reason else ''}"


def tool_name(cmd: Sequence[Any] | str) -> str:
    """``ffmpeg`` from ``C:\\bin\\ffmpeg.exe -i ...``."""
    first = _text(cmd).split()[0] if isinstance(cmd, (str, bytes)) else str(cmd[0]) if cmd else "tool"
    name = re.split(r"[\\/]", first)[-1]
    return re.sub(r"\.exe$", "", name, flags=re.IGNORECASE) or "tool"


class ToolFailed(subprocess.CalledProcessError):
    """A non-zero tool exit whose str() is the one-line summary (the command stays in ``self.cmd`` for the log)."""
    def __init__(self, tool: str, returncode: int, cmd: Sequence[Any], output: Any = None, stderr: Any = None) -> None:
        super().__init__(returncode, cmd, output, stderr)
        self.tool = tool

    @property
    def reason(self) -> str:
        return tool_reason(self.stderr, self.output)

    @property
    def log_line(self) -> str:
        """The summary plus the redacted command, for the log file."""
        return f"{self} ; command: {redact_command(self.cmd)}"

    def __str__(self) -> str:
        return format_tool_failure(self.tool, self.returncode, self.output, self.stderr)
