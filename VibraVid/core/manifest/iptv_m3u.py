# 27.12.26

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

_EXTINF_RE = re.compile(r"^#EXTINF:([^,]*),(.*)$", re.IGNORECASE)
_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
_VLCOPT_RE = re.compile(r"^#EXTVLCOPT:([^=]+)=(.*)$", re.IGNORECASE)
_HLS_TAGS = ("#EXT-X-TARGETDURATION", "#EXT-X-STREAM-INF", "#EXT-X-MEDIA-SEQUENCE", "#EXT-X-VERSION")


@dataclass
class IPTVChannel:
    index: int
    name: str
    url: str
    group: str = ""
    tvg_id: str = ""
    tvg_name: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    catchup: str = ""
    catchup_source: str = ""
    catchup_days: int | None = None


def is_iptv_m3u(content: str) -> bool:
    """Return True when *content* looks like an IPTV channel M3U list rather than an HLS manifest."""
    if not content:
        return False
    upper = content[:8192].upper()
    if "#EXTM3U" not in upper or "#EXTINF:" not in upper:
        return False
    if any(tag in upper for tag in _HLS_TAGS):
        return False
    return True


def parse_iptv_m3u(content: str, base_url: str = "") -> list[IPTVChannel]:
    """Parse an IPTV M3U playlist into an ordered list of 1-indexed ``IPTVChannel`` entries."""
    channels: list[IPTVChannel] = []
    pending_attrs: dict[str, str] | None = None
    pending_name = ""
    pending_headers: dict[str, str] = {}

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m = _EXTINF_RE.match(line)
        if m:
            meta, title = m.group(1), m.group(2).strip()
            pending_attrs = {am.group(1).lower(): am.group(2).strip() for am in _ATTR_RE.finditer(meta)}
            pending_name = title or pending_attrs.get("tvg-name", "") or f"Channel {len(channels) + 1}"
            pending_headers = {}
            continue

        vm = _VLCOPT_RE.match(line)
        if vm and pending_attrs is not None:
            opt_key = vm.group(1).strip().lower()
            opt_val = vm.group(2).strip()
            if opt_key == "http-user-agent" and opt_val:
                pending_headers["User-Agent"] = opt_val
            elif opt_key == "http-referrer" and opt_val:
                pending_headers["Referer"] = opt_val
            continue

        if line.startswith("#"):
            continue

        if pending_attrs is not None:
            resolved_url = urljoin(base_url, line) if base_url else line
            days_raw = pending_attrs.get("catchup-days", "")
            catchup_days = int(days_raw) if days_raw.isdigit() else None
            channels.append(
                IPTVChannel(
                    index=len(channels) + 1,
                    name=pending_name,
                    url=resolved_url,
                    group=pending_attrs.get("group-title", ""),
                    tvg_id=pending_attrs.get("tvg-id", ""),
                    tvg_name=pending_attrs.get("tvg-name", ""),
                    headers=dict(pending_headers),
                    catchup=pending_attrs.get("catchup", "").lower(),
                    catchup_source=pending_attrs.get("catchup-source", ""),
                    catchup_days=catchup_days,
                )
            )
            pending_attrs = None
            pending_name = ""
            pending_headers = {}

    return channels


def select_iptv_channel(channels: list[IPTVChannel], selector: str | None) -> IPTVChannel | None:
    """Pick one channel by 1-based index, exact name/tvg-id, or case-insensitive substring."""
    if not channels or not selector:
        return None
    sel = selector.strip()
    if sel.isdigit():
        idx = int(sel)
        for ch in channels:
            if ch.index == idx:
                return ch
        return None

    low = sel.lower()
    for ch in channels:
        if ch.name.lower() == low or (ch.tvg_id and ch.tvg_id.lower() == low):
            return ch
    for ch in channels:
        if low in ch.name.lower() or (ch.group and low in ch.group.lower()):
            return ch
    return None


def expand_iptv_catchup_url(channel: IPTVChannel, start_ts: int, end_ts: int) -> str:
    """Expand IPTV catch-up URL placeholders (`${start}`, `${end}`, `${duration}`, `{utc}`, `{utcend}`)."""
    duration = max(0, int(end_ts) - int(start_ts))
    template = channel.catchup_source
    if not template:
        return channel.url

    replacements = {
        "${start}": str(int(start_ts)),
        "${end}": str(int(end_ts)),
        "${duration}": str(duration),
        "{utc}": str(int(start_ts)),
        "{utcend}": str(int(end_ts)),
        "{duration}": str(duration),
    }
    expanded = template
    for token, val in replacements.items():
        expanded = expanded.replace(token, val)

    if channel.catchup == "append" or (not expanded.startswith(("http://", "https://")) and not expanded.startswith("/")):
        sep = "&" if ("?" in channel.url and expanded.startswith("?")) else ""
        if sep == "&":
            return channel.url + "&" + expanded.lstrip("?")
        return channel.url + expanded
    return urljoin(channel.url, expanded)
