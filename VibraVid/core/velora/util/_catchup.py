# 27.12.26

import re
import time
from datetime import datetime, timezone

_REL_RE = re.compile(r"^-(\d+(?:\.\d+)?)([smhd])$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_iso8601_utc(raw: str) -> float | None:
    """Parse an ISO-8601 timestamp (e.g. ``2026-12-27T15:00:00Z``) to UTC epoch seconds."""
    s = (raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return float(int(s))
    try:
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def parse_catchup_range(spec: str | None, *, now: float | None = None) -> tuple[float | None, float | None]:
    """Parse ``--catchup-range`` into ``(start_ts, end_ts)`` UTC epoch seconds.

    Supported formats:
      - Relative lookback: ``-30m``, ``-2h``, ``-90s``, ``-1d`` -> ``(now - delta, None)``
      - Epoch range: ``1700000000-1700001800``
      - ISO-8601 range: ``2026-12-27T15:00:00Z-2026-12-27T15:30:00Z`` or ``START..END``
    """
    s = (spec or "").strip()
    if not s:
        return None, None

    cur = time.time() if now is None else float(now)
    m = _REL_RE.match(s)
    if m:
        delta = float(m.group(1)) * _UNIT_SECONDS[m.group(2).lower()]
        return cur - delta, None

    if ".." in s:
        left, right = s.split("..", 1)
    elif re.match(r"^\d+-\d+$", s):
        left, right = s.split("-", 1)
    elif "Z-" in s or "z-" in s:
        idx = s.upper().find("Z-")
        left, right = s[: idx + 1], s[idx + 2 :]
    else:
        ts = parse_iso8601_utc(s)
        if ts is None:
            raise ValueError(f"Invalid --catchup-range format: {spec!r}")
        return ts, None

    start_ts = parse_iso8601_utc(left)
    end_ts = parse_iso8601_utc(right) if right.strip() else None
    if start_ts is None and end_ts is None:
        raise ValueError(f"Invalid --catchup-range format: {spec!r}")
    if start_ts is not None and end_ts is not None and end_ts <= start_ts:
        raise ValueError(f"--catchup-range end must be after start: {spec!r}")
    return start_ts, end_ts


def filter_hls_catchup_segments(
    segments: list[dict],
    *,
    live_from_start: bool = False,
    start_ts: float | None = None,
    end_ts: float | None = None,
) -> tuple[list[dict], bool]:
    """Filter HLS segments for catch-up / timeshift mode."""
    if start_ts is None and end_ts is None:
        return list(segments), False

    kept: list[dict] = []
    reached_end = False
    for seg in segments:
        pdt = seg.get("program_date_time")
        if pdt is None:
            kept.append(seg)
            continue
        dur = float(seg.get("duration") or 0.0)
        seg_end = pdt + dur
        if end_ts is not None and pdt >= end_ts:
            reached_end = True
            break
        if start_ts is not None and seg_end <= start_ts:
            continue
        kept.append(seg)

    return kept, reached_end
