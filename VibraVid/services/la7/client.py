# 13.12.26

import json
import re
from urllib.parse import urljoin, urlsplit

from VibraVid.utils.http_client import create_client, get_userAgent, get_with_retry


def _extract_video_data_block(html: str) -> dict | None:
    """Extract playback fields from La7's embedded videoData object."""
    pos = html.find("videoData")
    if pos == -1:
        return None
    colon = html.find(":", pos)
    start = html.find("{", colon)
    if start == -1:
        return None
    depth = 1
    end = -1
    position = start + 1
    while position < len(html) and depth > 0:
        if html[position] == "{":
            depth += 1
        elif html[position] == "}":
            depth -= 1
            if depth == 0:
                end = position
                break
        position += 1
    if end == -1:
        return None

    block = html[start : end + 1].replace('\\"', '"').replace('\\\\', '\\')
    result = {}
    for field in ("title", "nome"):
        match = re.search(r'"' + field + r'"\s*:\s*"([^"]+)"', block)
        if match:
            result[field] = match.group(1)
            break
    match = re.search(r'"cf_remote_url"\s*:\s*"([^"]+)"', block)
    if match:
        result["cf_remote_url"] = match.group(1)
    match = re.search(r'"drm"\s*:\s*(true|false)', block)
    if match:
        result["drm"] = match.group(1) == "true"
    return result or None


def _extract_player_settings(html: str) -> dict:
    """Extract player CDN and DRM settings from the page HTML."""
    result = {}
    unescaped = html.replace('\\"', '"').replace("\\\\", "\\")
    match = re.search(r'"playerSettings"\s*:\s*(\{.*?\})', unescaped, re.S)
    if not match:
        return result

    block = match.group(1)
    fields = {
        "abilitaDrm": r'"abilitaDrm"\s*:\s*(true|false)',
        "hostnameCdn": r'"hostnameCdn"\s*:\s*"([^"]+)"',
        "hostnameCdnDrm": r'"hostnameCdnDrm"\s*:\s*"([^"]+)"',
        "drmLicenseServer": r'"drmLicenseServer"\s*:\s*"([^"]+)"',
        "drmContentId": r'"drmContentId"\s*:\s*"([^"]+)"',
    }
    for key, pattern in fields.items():
        value = re.search(pattern, block)
        if value:
            raw_value = value.group(1)
            result[key] = raw_value == "true" if key == "abilitaDrm" else raw_value
    return result


def _build_stream_urls(
    video_data: dict,
    hostname_cdn: str,
    hostname_cdn_drm: str | None = None,
    is_drm: bool = False,
) -> dict:
    """Build DASH/HLS/MP4 URLs from La7's Kaltura remote paths."""
    upload_video = video_data.get("uploadVideo")
    cf_remote_url = (
        video_data.get("cf_remote_url")
        or (upload_video.get("cf_remote_url", "") if isinstance(upload_video, dict) else "")
    )
    if not cf_remote_url:
        return {}

    raw_paths = [path.strip() for path in cf_remote_url.split(",") if path.strip()]
    uses_content_paths = raw_paths[0].startswith("//content/")
    paths = [re.sub(r"/+", "/", path).replace(".mp4", "") for path in raw_paths]

    if is_drm and hostname_cdn_drm:
        entry_id = paths[0].lstrip("/") if paths else ""
        if not entry_id:
            return {}
        return {"dash": f"{hostname_cdn_drm}/{entry_id}/DASH/{entry_id}.mpd"}

    if uses_content_paths:
        transformed = [
            ("//" if index == 0 else "/") + path.lstrip("/")
            for index, path in enumerate(paths)
        ]
    else:
        transformed = []
        for path in paths:
            if path.startswith("/nk/"):
                transformed.append(path)
            elif path.startswith("/"):
                transformed.append("/nk" + path)
            else:
                transformed.append("/nk/" + path)

    joined = ",".join(transformed)
    dash_separator = "," if uses_content_paths else "/,"
    result = {
        "dash": f"{hostname_cdn}/local/dash/{dash_separator}{joined},.mp4.urlset/manifest.mpd",
        "hls": f"{hostname_cdn}/local/hls/,{joined},.mp4.urlset/master.m3u8",
    }

    mp4_path = paths[0] if paths else ""
    if mp4_path.startswith("/nk/"):
        result["mp4"] = f"{hostname_cdn}{mp4_path}.mp4"
    elif mp4_path.startswith("/"):
        result["mp4"] = f"{hostname_cdn}/nk{mp4_path}.mp4"
    else:
        result["mp4"] = f"{hostname_cdn}/nk/{mp4_path}.mp4"
    return result


def _extract_dash_url(html: str) -> str | None:
    """Construct a legacy DASH URL from Kaltura flavor IDs in the page."""
    match = re.search(
        r'https?://awsvodpkg\.iltrovatore\.it/content/entry/data/0/(\d+)/(0_[a-z0-9]{8})_0_[a-z0-9]{8}_\d+\.mp4',
        html,
    )
    if not match:
        return None
    partner_id, entry_id = match.groups()
    flavor_pattern = rf"{re.escape(entry_id)}_0_([a-z0-9]+)"
    flavors = list(dict.fromkeys(re.findall(flavor_pattern, html)))
    if len(flavors) < 2:
        return None
    return (
        "https://awsvodpkg.iltrovatore.it/local/dash//,"
        f"/content/entry/data/0/{partner_id}/{entry_id}_0_{flavors[0]}_1,"
        f"/content/entry/data/0/{partner_id}/{entry_id}_0_{flavors[1]}_1,"
        ".mp4.urlset/manifest.mpd"
    )


def _jsonld(html: str) -> list[dict]:
    result = []
    for raw in re.findall(
        r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
        html,
        re.I | re.S,
    ):
        try:
            value = json.loads(raw.strip())
        except (TypeError, ValueError):
            continue
        result.extend(value if isinstance(value, list) else [value])
    return [item for item in result if isinstance(item, dict)]


def _la7play_metadata(html: str) -> dict | None:
    """Read the public Next.js player metadata without executing JavaScript."""
    chunks = re.findall(
        r'self\.__next_f\.push\(\[(?:1|2),("(?:\\.|[^"\\])*")\]\)',
        html,
    )
    decoded = []
    for chunk in chunks:
        try:
            decoded.append(json.loads(chunk))
        except (TypeError, ValueError):
            continue
    payload = "".join(decoded)
    if not payload:
        return None

    def field(key: str) -> str | None:
        match = re.search(r'"' + re.escape(key) + r'":"([^"]*)"', payload)
        return match.group(1) if match else None

    remote = field("cf_remote_url")
    cdn = field("hostnameCdn")
    if not remote or not cdn:
        return None

    # A content-level DRM flag must take precedence over any playback URL.
    drm_flag = re.search(r'"drm":(true|false)', payload)
    drm = drm_flag is not None and drm_flag.group(1) == "true"
    if not drm_flag:
        return None  # Fail closed when protection status cannot be determined.

    # Restrict URL construction to the provider's HTTPS CDN and its paths.
    cdn_parts = urlsplit(cdn)
    if cdn_parts.scheme != "https" or not cdn_parts.netloc or cdn_parts.username or cdn_parts.password:
        return None
    old_entry_id = field("cf_old_entry_id")
    is_new = old_entry_id is None  # JSON null is represented by an absent quoted value.
    paths = []
    for path in remote.split(","):
        path = path.strip()
        if not path.startswith("/") or "?" in path or "#" in path or ".." in path:
            return None
        path = re.sub(r"\.mp4$", "", path)
        if is_new and not path.startswith("/nk/"):
            path = "/nk" + path
        paths.append(path)

    if not paths:
        return None
    joined = ",".join(paths)
    base = cdn.rstrip("/")
    return {
        "dash_url": f"{base}/local/dash/,{joined},.mp4.urlset/manifest.mpd",
        "hls_url": f"{base}/local/hls/,{joined},.mp4.urlset/master.m3u8",
        "drm": "DRM" if drm else None,
    }


def _collect_fallback_sources(html: str, page_url: str) -> list[dict]:
    """Collect fallback stream sources from JSON-LD and raw HTML regex."""
    sources = []
    for item in _jsonld(html):
        content_url = item.get("contentUrl")
        if isinstance(content_url, str):
            sources.append(urljoin(page_url, content_url))
    sources.extend(
        re.findall(
            r'https?[^"\'\s<>]+(?:\.mp4|\.m3u8|\.mpd)(?:\?[^"\'\s<>]*)?',
            html,
            re.I,
        )
    )
    return [
        {"url": url, "path": url.split("?", 1)[0].lower()} for url in dict.fromkeys(sources)
    ]


def _pick_fallback_sources(sources: list[dict], html: str) -> dict[str, str | None]:
    mp4_sources = [s for s in sources if s["path"].endswith(".mp4")]
    hls_sources = [s for s in sources if ".m3u8" in s["path"] and "la7-vh.akamaihd.net" not in s["url"]]
    dash_sources = [s for s in sources if ".mpd" in s["path"]]

    constructed_dash = _extract_dash_url(html)

    mp4_url = max(mp4_sources, key=len, default=None)["url"] if mp4_sources else None
    hls_url = hls_sources[0]["url"] if hls_sources else None
    dash_url = dash_sources[0]["url"] if dash_sources else None

    if constructed_dash:
        dash_url = constructed_dash

    return {
        "mp4": mp4_url,
        "hls": hls_url,
        "dash": dash_url,
    }


def _build_info_from_page(
    html: str,
    page_url: str,
    info: dict | None,
    player_settings: dict,
) -> dict:
    if not info:
        # Only playerSettings present: no stream data
        return {
            "title": page_url.rsplit("/", 1)[-1],
            "mp4_url": None,
            "hls_url": None,
            "dash_url": None,
            "drm": None,
            "hostname_cdn": None,
            "cf_remote_url": "",
            "drm_license_server": "",
            "drm_token_endpoint": "",
            "drm_content_id": "",
            "abilita_drm": bool(player_settings.get("abilitaDrm", False)),
        }

    title = info.get("title") or info.get("nome") or ""
    if not title:
        title = page_url.rsplit("/", 1)[-1]

    # An explicit videoData flag is authoritative; playerSettings is only a fallback.
    video_data_drm = info.get("drm")
    abilita_drm = (
        bool(video_data_drm)
        if video_data_drm is not None
        else bool(player_settings.get("abilitaDrm", False))
    )

    # Choose CDN: DRM content uses hostnameCdnDrm, otherwise hostnameCdn
    if abilita_drm:
        hostname_cdn = player_settings.get("hostnameCdnDrm") or "https://d3iki3eydrtvsa.cloudfront.net"
    else:
        hostname_cdn = (
            player_settings.get("hostnameCdn") or "https://awsvodpkg.iltrovatore.it"
        )

    drm_license_server = player_settings.get("drmLicenseServer", "")
    drm_token_endpoint = player_settings.get("drmTokenEndpoint", "")
    drm_content_id = player_settings.get("drmContentId", "")

    # Determine DRM type
    drm_type = None
    if abilita_drm:
        dl = drm_license_server.lower()
        if "widevine" in dl:
            drm_type = "Widevine"
        elif "playready" in dl:
            drm_type = "PlayReady"
        # videoData.drm=true without a license server still implies Widevine
        if drm_type is None and video_data_drm:
            drm_type = "Widevine"

    # Build stream URLs (DRM content uses cloudfront path format on hostnameCdnDrm)
    stream_urls = _build_stream_urls(
        info,
        hostname_cdn,
        hostname_cdn_drm=player_settings.get("hostnameCdnDrm"),
        is_drm=abilita_drm,
    )

    # For DRM content from la7 (legacy flavor URLs), also try constructing from sources
    if abilita_drm and not stream_urls:
        # try the legacy dash URL extraction from html
        dash_url = _extract_dash_url(html)
        if dash_url:
            stream_urls = {"dash": dash_url}

    return {
        "title": re.sub(r"\s+", " ", str(title)).strip(),
        "mp4_url": stream_urls.get("mp4"),
        "hls_url": stream_urls.get("hls"),
        "dash_url": stream_urls.get("dash"),
        "drm": drm_type,
        "hostname_cdn": hostname_cdn,
        "cf_remote_url": info.get("cf_remote_url", ""),
        "drm_license_server": drm_license_server,
        "drm_token_endpoint": drm_token_endpoint,
        "drm_content_id": drm_content_id,
        "abilita_drm": abilita_drm,
    }


def get_playback_info(page_url: str) -> dict:
    with create_client(
        headers={"user-agent": get_userAgent(), "referer": page_url}
    ) as client:
        response = get_with_retry(client, page_url)
        response.raise_for_status()
        html = response.text

    info = _extract_video_data_block(html)
    player_settings = _extract_player_settings(html)

    # If videoData was extracted, use it (primary path from la7-2)
    if info is not None:
        return _build_info_from_page(html, page_url, info, player_settings)

    # Try legacy Next.js metadata before playerSettings-only fallback
    la7play = _la7play_metadata(html)
    if la7play:
        drm = la7play.get("drm")
        if drm:
            # Never offer a protected source to the non-DRM download path.
            return {
                "title": page_url.rsplit("/", 1)[-1],
                "mp4_url": None,
                "hls_url": None,
                "dash_url": None,
                "drm": drm,
                "hostname_cdn": None,
                "cf_remote_url": "",
                "drm_license_server": "",
                "drm_token_endpoint": "",
                "drm_content_id": "",
                "abilita_drm": True,
            }
        return {
            "title": page_url.rsplit("/", 1)[-1],
            "mp4_url": None,
            "hls_url": la7play.get("hls_url"),
            "dash_url": la7play.get("dash_url"),
            "drm": None,
            "hostname_cdn": None,
            "cf_remote_url": "",
            "drm_license_server": "",
            "drm_token_endpoint": "",
            "drm_content_id": "",
            "abilita_drm": False,
        }

    # If no videoData but playerSettings present, treat as fallback
    if player_settings:
        return _build_info_from_page(html, page_url, {}, player_settings)

    # Legacy JSON-LD / regex fallback
    sources = _collect_fallback_sources(html, page_url)
    paths = _pick_fallback_sources(sources, html)

    title = None
    for item in _jsonld(html):
        if item.get("name"):
            title = item.get("name")
            break
    title = re.sub(r"\s+", " ", str(title or "")).strip() or page_url.rsplit("/", 1)[-1]

    return {
        "title": title,
        "mp4_url": paths["mp4"],
        "hls_url": paths["hls"],
        "dash_url": paths["dash"],
        "drm": None,
        "hostname_cdn": None,
        "cf_remote_url": "",
        "drm_license_server": "",
        "drm_token_endpoint": "",
        "drm_content_id": "",
        "abilita_drm": False,
    }