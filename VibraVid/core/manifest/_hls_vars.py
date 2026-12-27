# 27.12.26

import re
from urllib.parse import parse_qs, urlparse

_DEFINE_RE = re.compile(r"^#EXT-X-DEFINE:(.+)$", re.IGNORECASE)
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|([^,\s]+))')
_VAR_REF_RE = re.compile(r"\{\$([A-Za-z0-9_-]+)\}")


def parse_hls_defines(
    content: str,
    playlist_url: str = "",
    master_vars: dict[str, str] | None = None,
) -> dict[str, str]:
    """Parse RFC 8216bis `#EXT-X-DEFINE` tags (NAME/VALUE, IMPORT, QUERYPARAM)."""
    variables: dict[str, str] = {}
    query_params: dict[str, list[str]] | None = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        m = _DEFINE_RE.match(line)
        if not m:
            continue
        attrs: dict[str, str] = {}
        for am in _ATTR_RE.finditer(m.group(1)):
            attrs[am.group(1).upper()] = am.group(3) if am.group(3) is not None else (am.group(4) or "")

        if "NAME" in attrs and "VALUE" in attrs:
            variables[attrs["NAME"]] = attrs["VALUE"]
        elif "IMPORT" in attrs and master_vars:
            name = attrs["IMPORT"]
            if name in master_vars:
                variables[name] = master_vars[name]
        elif "QUERYPARAM" in attrs and playlist_url:
            name = attrs["QUERYPARAM"]
            if query_params is None:
                query_params = parse_qs(urlparse(playlist_url).query, keep_blank_values=True)
            vals = query_params.get(name)
            if vals:
                variables[name] = vals[0]

    return variables


def substitute_hls_vars(text: str, variables: dict[str, str] | None) -> str:
    """Replace `{$name}` references in *text* with values from *variables* (unknown names stay untouched)."""
    if not text or not variables or "{$" not in text:
        return text
    return _VAR_REF_RE.sub(lambda m: variables.get(m.group(1), m.group(0)), text)
