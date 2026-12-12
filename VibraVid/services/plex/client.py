# 09.12.26

import logging
import re
import threading
import uuid
from urllib.parse import urlencode

from VibraVid.services._base.login_status import Login
from VibraVid.utils import config_manager
from VibraVid.utils.http_client import create_client, get_headers, get_my_location

logger = logging.getLogger(__name__)

ANONYMOUS_URL = "https://plex.tv/api/v2/users/anonymous"
USER_URL = "https://plex.tv/api/v2/user"
DISCOVER_BASE = "https://discover.provider.plex.tv"
VOD_BASE = "https://vod.provider.plex.tv"
# Country selects metadata language; [plex].language overrides it.
LANGUAGE = "it"
# This map also drives the service's supported-region gate.
_LANGUAGE_BY_COUNTRY = {
    "US": "en",
    "GB": "en",
    "CA": "en",
    "AU": "en",
    "NZ": "en",
    "IE": "en",
    "IT": "it",
    "DE": "de",
    "AT": "de",
    "CH": "de",
    "FR": "fr",
    "BE": "fr",
    "ES": "es",
    "MX": "es",
    "AR": "es",
    "NL": "nl",
    "SE": "sv",
    "NO": "nb",
    "DK": "da",
    "FI": "fi",
    "BR": "pt",
    "PT": "pt",
    "PL": "pl",
}
SUPPORTED_COUNTRIES = tuple(_LANGUAGE_BY_COUNTRY)
_COUNTRY_ALIASES = {
    "USA": "US",
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
    "UK": "GB",
    "CAN": "CA",
    "AUS": "AU",
    "NZL": "NZ",
    "IRL": "IE",
    "ITA": "IT",
    "ITALY": "IT",
    "ITALIA": "IT",
    "DEU": "DE",
    "GERMANY": "DE",
    "AUT": "AT",
    "CHE": "CH",
    "SWITZERLAND": "CH",
    "FRA": "FR",
    "FRANCE": "FR",
    "BEL": "BE",
    "ESP": "ES",
    "SPAIN": "ES",
    "MEX": "MX",
    "MEXICO": "MX",
    "ARG": "AR",
    "ARGENTINA": "AR",
    "NLD": "NL",
    "NETHERLANDS": "NL",
    "SWE": "SE",
    "SWEDEN": "SE",
    "NOR": "NO",
    "NORWAY": "NO",
    "DNK": "DK",
    "DENMARK": "DK",
    "FIN": "FI",
    "FINLAND": "FI",
    "BRA": "BR",
    "BRAZIL": "BR",
    "PRT": "PT",
    "PORTUGAL": "PT",
    "POL": "PL",
    "POLAND": "PL",
}
_detected_language: str | None = None
_cached_country: str | None = None
_RATING_KEY_RE = re.compile(r"^[0-9a-f]{24}$", re.I)

# Tokens stay in memory; a rejected account token falls back to anonymous.
_cached_token: str | None = None
_rejected_token: str | None = None
_client_identifier: str | None = None
_token_lock = threading.Lock()

_TOKEN_COOKIE_NAMES = ("myplexaccesstoken", "x-plex-token", "plex-token", "authtoken", "auth-token", "token")


def _login_cookies() -> dict[str, str]:
    """Browser cookies (or plain token) configured in the [plex] section of login.toml."""
    try:
        return config_manager.login.get_cookies("plex") or {}
    except Exception:
        return {}


def _account_token_from_login() -> str | None:
    """Account X-Plex-Token from the login.toml cookies/token, if a plausible one is present."""
    lowered: dict[str, str] = {}
    for name, value in _login_cookies().items():
        value = str(value or "").strip().strip('"')
        if value and " " not in value and ";" not in value:
            lowered[str(name).strip().lower()] = value

    for name in _TOKEN_COOKIE_NAMES:
        token = lowered.get(name)
        if token and len(token) >= 12:
            return token

    for name, value in lowered.items():
        if "plex" in name and "token" in name and len(value) >= 12:
            return value

    return None


def is_rating_key(value) -> bool:
    """True if *value* looks like a Plex ratingKey (24 hex chars)."""
    return bool(value) and bool(_RATING_KEY_RE.match(str(value).strip()))


def get_client_identifier() -> str:
    """Return the per-process X-Plex-Client-Identifier."""
    global _client_identifier

    if not _client_identifier:
        _client_identifier = str(uuid.uuid4())
    return _client_identifier


def _normalize_country(raw) -> str:
    """Normalize a configured/detected country value to a 2-letter code ("" when unknown)."""
    value = str(raw or "").strip().upper()
    if not value:
        return ""
    if value in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[value]
    return value if len(value) == 2 and value.isalpha() else ""


def get_country() -> str:
    """Return the process-cached country inferred from the public IP."""
    global _cached_country
    if _cached_country is not None:
        return _cached_country

    try:
        _cached_country = _normalize_country(get_my_location().get("country_code"))
    except Exception:
        _cached_country = ""
    return _cached_country


def _language() -> str:
    """Metadata language for this process: [plex] language from config.toml if set, else the effective country's language (US -> en, IT -> it), else "it"."""
    global _detected_language
    if _detected_language:
        return _detected_language

    configured = ""
    try:
        for section in ("plex", "PLEX"):
            configured = str(config_manager.config.get(section, "language", default="") or "").strip()
            if configured:
                break
    except Exception:
        configured = ""
    if configured:
        _detected_language = configured.lower()
        return _detected_language

    _detected_language = _LANGUAGE_BY_COUNTRY.get(get_country(), LANGUAGE)
    return _detected_language


def _headers(token: str | None = None) -> dict:
    headers = get_headers()
    headers.update(
        {
            "Accept": "application/json",
            "Origin": "https://watch.plex.tv",
            "Referer": "https://watch.plex.tv/",
            "X-Plex-Client-Identifier": get_client_identifier(),
            "X-Plex-Language": _language(),
            "X-Plex-Product": "Plex Mediaverse",
        }
    )
    if token:
        headers["X-Plex-Token"] = token
    return headers


def _fetch_anonymous_token() -> str:
    """Request a fresh anonymous Plex token (Plex AVOD needs no account)."""
    with create_client(headers=_headers(), cookies=_login_cookies() or None) as client:
        response = client.post(ANONYMOUS_URL, params={"X-Plex-Language": _language()})
    response.raise_for_status()

    token = response.json().get("authToken")
    if not token:
        raise Exception("Plex anonymous token request returned no authToken")
    Login.show(Login.ANONYMOUS)
    return str(token)


def _validate_account_token(token: str) -> str | None:
    """Return username if valid, None if rejected/anonymous, or "" if inconclusive."""
    try:
        with create_client(headers=_headers(token), cookies=_login_cookies() or None) as client:
            response = client.get(USER_URL, params={"X-Plex-Language": _language(), "X-Plex-Token": token})
    except Exception:
        return ""

    if response.status_code in (401, 403):
        return None

    if response.status_code == 200:
        try:
            data = response.json() or {}
        except Exception:
            return ""
        if data.get("anonymous") is True:
            return None
        return str(data.get("username") or data.get("title") or "")

    return ""


def get_anonymous_token(force_refresh: bool = False) -> str:
    """Return the Plex token: the account token from login.toml when configured and accepted, else an anonymous one (in-memory only)."""
    global _cached_token, _rejected_token

    if not force_refresh and _cached_token:
        return _cached_token

    with _token_lock:
        if not force_refresh and _cached_token:
            return _cached_token

        account_token = _account_token_from_login()
        if account_token and account_token != _rejected_token:
            username = _validate_account_token(account_token)
            if username is not None:
                _cached_token = account_token
                Login.show(Login.ACCOUNT, username)
                return _cached_token
            _rejected_token = account_token
            logger.warning("Plex: token from login.toml not accepted as an account token, falling back to anonymous")

        _cached_token = _fetch_anonymous_token()
        return _cached_token


def invalidate_token() -> None:
    """Forget the in-memory token (e.g. after the server rejected it with 401)."""
    global _cached_token, _rejected_token

    if _cached_token:
        _rejected_token = _cached_token
    _cached_token = None


def _request_json(url: str, params: dict | None = None) -> dict:
    """GET JSON with a Plex token, refreshing once after a 401."""
    for attempt in range(2):
        token = get_anonymous_token(force_refresh=attempt > 0)
        with create_client(headers=_headers(token), cookies=_login_cookies() or None) as client:
            response = client.get(url, params=params)

        if response.status_code == 401 and attempt == 0:
            invalidate_token()
            continue

        response.raise_for_status()
        return response.json()

    raise Exception(f"Plex request failed: {url}")  # pragma: no cover


def _metadata_list(data: dict) -> list[dict]:
    return ((data or {}).get("MediaContainer") or {}).get("Metadata") or []


def _is_avod(meta: dict, group_id: str) -> bool:
    """True if a Discover search result is actually playable on Plex AVOD (VOD provider)."""
    source = str(meta.get("source") or "")
    playable = str(meta.get("playableKey") or "")
    return (
        "tv.plex.provider.vod" in source
        or "tv.plex.provider.vod" in playable
        or (group_id == "plex" and not source and not playable)
    )


def search_titles(query: str, limit: int = 20) -> list[dict]:
    """Search AVOD, merge up to five Discover responses, then rank and cap results."""
    normalized_query = (query or "").strip().lower()
    params = {
        "query": query,
        "searchTypes": "movies,tv",
        "searchProviders": "discover,plexAVOD,plexFAST",
        "includeMetadata": 1,
        "limit": max(limit * 3, 50),
    }

    def _prioritize(items: list[dict]) -> list[dict]:
        def _tier(meta: dict) -> int:
            title = str(meta.get("title") or "").strip().lower()
            if title == normalized_query:
                return 0
            return 1 if normalized_query and normalized_query in title else 2

        return sorted(items, key=_tier)

    results: list[dict] = []
    seen: set[str] = set()
    exact_present = False
    for attempt in range(5):
        data = _request_json(f"{DISCOVER_BASE}/library/search", params=params)
        container = data.get("MediaContainer", {}) or {}
        for group in container.get("SearchResults", []) or []:
            group_id = str(group.get("id") or "").lower()
            for item in group.get("SearchResult", []) or []:
                meta = item.get("Metadata") or {}
                if not meta or not _is_avod(meta, group_id):
                    continue

                dedupe_key = str(meta.get("ratingKey") or meta.get("slug") or "")
                if dedupe_key and dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                results.append(meta)

                exact_present |= str(meta.get("title") or "").strip().lower() == normalized_query
                if len(results) >= limit and (attempt > 0 or exact_present):
                    return _prioritize(results)[:limit]

    return _prioritize(results)[:limit]


def get_metadata_matches(url_path: str) -> list[dict]:
    """Map a watch-page path to canonical VOD metadata matches."""
    path = str(url_path or "").strip()
    if not path:
        return []
    if not path.startswith("/"):
        path = "/" + path
    data = _request_json(f"{DISCOVER_BASE}/library/metadata/matches", params={"url": path})
    return _metadata_list(data)


def _identifier_path(identifier: str) -> str:
    """Normalize a ratingKey / ``movie:<slug>`` / ``show:<slug>`` / metadata path to a VOD API path."""
    ident = str(identifier or "").strip()
    if not ident:
        raise ValueError("Empty Plex identifier")

    if ident.startswith("http"):
        match = re.search(r"(/library/metadata/[^?#]+)", ident)
        if not match:
            raise ValueError(f"Cannot extract a metadata path from URL: {ident}")
        return match.group(1)

    if ident.startswith("/"):
        return ident

    # ratingKey, "movie:<slug>" and "show:<slug>" all hang off the same prefix.
    return f"/library/metadata/{ident}"


def slug_identifier(kind: str, slug: str) -> str:
    """Build the VOD metadata identifier for a watch-page slug."""
    prefix = "movie" if str(kind).lower() == "movie" else "show"
    return f"{prefix}:{slug}"


def get_metadata_list(identifier: str, params: dict | None = None) -> list[dict]:
    """Fetch metadata, retrying transient VOD-provider failures up to three times."""
    last_error: Exception | None = None
    for _attempt in range(3):
        try:
            return _metadata_list(_request_json(f"{VOD_BASE}{_identifier_path(identifier)}", params=params))
        except Exception as error:
            last_error = error
    raise last_error  # type: ignore[misc]


def get_metadata(identifier: str) -> dict | None:
    """Fetch the first Metadata entry for *identifier*, or None when not found."""
    metas = get_metadata_list(identifier)
    return metas[0] if metas else None


def get_children(identifier: str, type_filter: int | None = None) -> list[dict]:
    """List the children of a show/season (``.../<id>/children``), optionally filtered by Plex type."""
    base = _identifier_path(identifier).removesuffix("/children")
    params = {"type": type_filter} if type_filter is not None else None
    data = _request_json(f"{VOD_BASE}{base}/children", params=params)
    return _metadata_list(data)


def get_playback_sources(metadata: dict) -> dict[str, dict]:
    """Map available DASH/HLS streams to their part and DRM metadata."""
    sources: dict[str, dict] = {}
    for media in (metadata or {}).get("Media", []) or []:
        protocol = str(media.get("protocol") or "").strip().lower()
        parts = media.get("Part") or []
        part = parts[0] if parts else {}

        key = part.get("key") or None
        if protocol and key and protocol not in sources:
            sources[protocol] = {
                "key": key,
                "drm": bool(media.get("drm") or part.get("drm")),
                "drm_type": str(part.get("drm") or "").strip().lower() or None,
                "license": part.get("license") or None,
                "certificate": part.get("certificate") or None,
                "media": media,
            }
    return sources


def build_manifest_url(part_key: str, token: str | None = None) -> tuple[str, dict]:
    """Build the full manifest URL (with token query params) and request headers for a part key."""
    token = token or get_anonymous_token()
    params = {"includeAllStreams": 1, "X-Plex-Token": token, "X-Plex-Product": "Plex Mediaverse", "X-Plex-Language": _language(), "X-Plex-Client-Identifier": get_client_identifier()}
    base = part_key if part_key.startswith("http") else f"{VOD_BASE}{part_key}"
    return f"{base}?{urlencode(params)}", _headers(token)


def build_license_url(license_path: str, drm_type: str, token: str | None = None) -> tuple[str, dict]:
    """Build the license URL; Plex requires lowercase token and DRM query params."""
    token = token or get_anonymous_token()
    params = {"x-plex-drm": drm_type, "x-plex-token": token}
    base = license_path if license_path.startswith("http") else f"{VOD_BASE}{license_path}"
    return f"{base}?{urlencode(params)}", _headers(token)


def get_playback(identifier: str, protocol: str = "dash") -> dict | None:
    """Resolve a VOD identifier to a free stream or a supported Widevine stream."""
    metadata = get_metadata(identifier)
    if not metadata:
        return None

    sources = get_playback_sources(metadata)
    preferred = str(protocol or "dash").strip().lower()
    order = [preferred] + [p for p in ("dash", "hls") if p != preferred]

    def _result(proto: str, source: dict) -> dict:
        url, headers = build_manifest_url(source["key"])
        result = {
            "url": url,
            "headers": headers,
            "protocol": proto,
            "drm": source["drm"],
            "drm_type": source["drm_type"],
            "license_url": None,
            "license_headers": None,
        }
        if source["drm"] and source["drm_type"] == "widevine" and source["license"]:
            license_url, license_headers = build_license_url(source["license"], source["drm_type"])
            result["license_url"] = license_url
            result["license_headers"] = license_headers
        return result

    for proto in order:
        source = sources.get(proto)
        if source and not source["drm"]:
            return _result(proto, source)

    for proto in ("dash", "hls"):
        source = sources.get(proto)
        if source and source["drm"] and source["drm_type"] == "widevine" and source["license"]:
            if proto != preferred:
                logger.warning(f"Plex title '{metadata.get('title')}': using the Widevine {proto} stream for the DRM license")
            return _result(proto, source)

    drm_types = sorted({source["drm_type"] for source in sources.values() if source["drm"] and source["drm_type"]})
    if drm_types:
        raise Exception(f"Plex title '{metadata.get('title')}' is DRM protected ({', '.join(drm_types)}), download not supported")

    return None
