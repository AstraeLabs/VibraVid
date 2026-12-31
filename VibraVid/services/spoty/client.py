import base64
import contextlib
import hashlib
import hmac
import json
import logging
import re
import struct
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

SPOTIFY_GRAPHQL_URL = "https://api-partner.spotify.com/pathfinder/v2/query"

_HASH_SEARCH = "fcad5a3e0d5af727fb76966f06971c19cfa2275e6ff7671196753e008611873c"
_HASH_GET_TRACK = "612585ae06ba435ad26369870deaae23b5c8800a256cd8a57e08eddc25a37294"
_HASH_GET_ALBUM = "b9bfabef66ed756e5e13f68a942deb60bd4125ec1f1be8cc42769dc0259b4b10"
_HASH_FETCH_PLAYLIST = "21ea11a6ac75a5f3e01fd365d29c18e0a4a8b7dc09f89bbb5d73910190c6acaf"

_TOTP_VERSION = 61
_TOTP_SECRETS: dict[int, list[int]] = {
    59: [123, 105, 79, 70, 110, 59, 52, 125, 60, 49, 80, 70, 89, 75, 80, 86, 63, 53, 123, 37, 117, 49, 52, 93, 77, 62, 47, 86, 48, 104, 68, 72],
    60: [79, 109, 69, 123, 90, 65, 46, 74, 94, 34, 58, 48, 70, 71, 92, 85, 122, 63, 91, 64, 87, 87],
    61: [44, 55, 47, 42, 70, 40, 34, 114, 76, 74, 50, 111, 120, 97, 75, 76, 94, 102, 43, 69, 49, 120, 118, 80, 64, 78],
}
_SECRETS_URL = "https://raw.githubusercontent.com/xyloflake/spot-secrets-go/main/secrets/secretDict.json"
_CACHED_SECRETS: dict[int, list[int]] | None = None


def _get_secrets() -> dict[int, list[int]]:
    global _CACHED_SECRETS
    if _CACHED_SECRETS is None:
        try:
            resp = httpx.get(_SECRETS_URL, timeout=5.0)
            if resp.status_code == 200:
                _CACHED_SECRETS = {int(k): v for k, v in resp.json().items()}
        except Exception as exc:
            logger.warning(f"[spotiflac] Could not fetch remote TOTP secrets: {exc}")
        if _CACHED_SECRETS is None:
            _CACHED_SECRETS = _TOTP_SECRETS
    return _CACHED_SECRETS


def _compute_secret(version: int, secrets_dict: dict[int, list[int]]) -> str:
    secret_list = secrets_dict.get(version) or secrets_dict[max(secrets_dict)]
    joined = "".join(str(value ^ ((index % 33) + 9)) for index, value in enumerate(secret_list))
    return base64.b32encode(joined.encode("ascii")).decode().rstrip("=")


def generate_spotify_totp(timestamp: float | None = None, version: int | None = None) -> tuple[str, int]:
    try:
        secrets = _get_secrets()
        version = max(secrets) if version is None else version
        secret = _compute_secret(version, secrets)
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
        counter = int(time.time() if timestamp is None else timestamp) // 30
        digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
        return f"{code:06d}", version
    except Exception as exc:
        logger.exception(f"[spotiflac] TOTP generation error: {exc}")
        return "", (version or _TOTP_VERSION)


def _dig(node: Any, *keys: str) -> dict:
    for key in keys:
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def _iso_date(node: Any) -> str:
    value = _dig(node, "date").get("isoString")
    return value if isinstance(value, str) else ""


def _name(node: Any, default: str) -> str:
    if not isinstance(node, dict):
        return default
    value = node.get("name")
    return value if isinstance(value, str) and value.strip() else default


def _safe_duration_ms(raw: Any) -> int:
    if isinstance(raw, dict):
        return int(raw.get("totalMilliseconds") or 0)
    return int(raw or 0)


def _artist_name(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    profile = item.get("profile")
    return _name(profile if isinstance(profile, dict) else item, "")


def _extract_artist_names(artists_data: Any) -> list[str]:
    if isinstance(artists_data, dict):
        items = artists_data.get("items")
        if isinstance(items, list) and items:
            return [name for item in items if (name := _artist_name(item))]
        return [name] if (name := _artist_name(artists_data)) else []
    if isinstance(artists_data, list):
        return [name for item in artists_data if (name := _artist_name(item))]
    return []


def _join_artists(artists_data: Any) -> str:
    return ", ".join(_extract_artist_names(artists_data))


def _node_id(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    nid = node.get("id")
    if isinstance(nid, str) and nid:
        return nid
    uri = node.get("uri", "")
    return uri.rsplit(":", 1)[-1] if isinstance(uri, str) and ":" in uri else ""


def _best_cover(cover_urls: dict) -> str:
    """Estrae l'URL della cover dal formato Spotify attuale (`sources`) o legacy (`large/medium/small`)."""
    if not isinstance(cover_urls, dict):
        return ""
    sources = cover_urls.get("sources")
    if isinstance(sources, list) and sources:
        candidates = [s for s in sources if isinstance(s, dict) and s.get("url")]
        if candidates:
            best = max(candidates, key=lambda s: s.get("height") or 0)
            return best.get("url", "")
    return cover_urls.get("large") or cover_urls.get("medium") or cover_urls.get("small", "") or ""


def _track_url(track_id: str) -> str:
    return f"https://open.spotify.com/track/{track_id}"


_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)


class SpotifyAuth:
    """Handles Spotify Web Player authentication: session, access token, client token."""

    def __init__(self, timeout: int = 15) -> None:
        self.timeout = timeout
        self._session = self._new_session()
        self.access_token = ""
        self.client_token = ""
        self.client_id = ""
        self.device_id = ""
        self.client_version = ""

    def _new_session(self, refresh: bool = False) -> httpx.Client:
        options = {
            "limits": httpx.Limits(max_keepalive_connections=15, max_connections=30)
        } if refresh else {"follow_redirects": True}
        return httpx.Client(
            timeout=self.timeout,
            headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "gzip, deflate"},
            **options,
        )

    def _get_session_info(self) -> None:
        resp = self._session.get("https://open.spotify.com")
        resp.raise_for_status()

        match = re.search(
            r'<script[^>]+id=["\']appServerConfig["\'][^>]*>([^<]+)</script>',
            resp.text,
            re.IGNORECASE,
        )
        if match:
            try:
                decoded = base64_b64decode(match.group(1)).decode("utf-8")
                cfg = json.loads(decoded)
                self.client_version = cfg.get("clientVersion", self.client_version)
            except Exception as e:
                logger.debug(f"[spotiflac] Error decoding appServerConfig: {e}")

        if not self.client_version:
            fallback = re.search(r'"clientVersion"\s*:\s*"([^"]+)"', resp.text)
            if fallback:
                self.client_version = fallback.group(1)
                logger.debug(f"[spotiflac] clientVersion fallback: {self.client_version}")

        self.device_id = cast_str(self._session.cookies.get("sp_t", ""))
        if not self.device_id:
            cookie_header = resp.headers.get("set-cookie", "")
            cookie_match = re.search(r"sp_t=([^;]+)", cookie_header)
            if cookie_match:
                self.device_id = cookie_match.group(1)
        logger.debug(f"[spotiflac] _get_session_info: device_id={self.device_id}")

    def _get_access_token(self) -> None:
        code, ver = generate_spotify_totp()

        params = {
            "reason": "init",
            "productType": "web-player",
            "totp": code,
            "totpVer": str(ver),
            "totpServer": code,
        }

        headers = {"User-Agent": _USER_AGENT, "Content-Type": "application/json;charset=UTF-8"}

        try:
            resp = self._session.get(
                "https://open.spotify.com/api/token",
                params=params,
                headers=headers,
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            self.access_token = data.get("accessToken", "")
            self.client_id = data.get("clientId", "")
            logger.debug(
                f"[spotiflac] Access token acquired: {self.access_token[:20] if self.access_token else 'empty'}...",
            )
            if not self.device_id:
                self.device_id = cast_str(self._session.cookies.get("sp_t", ""))
        except Exception as e:
            logger.exception(f"[spotiflac] Failed to get access token: {e}")
            raise

    def _get_client_token(self) -> None:
        if not (self.client_id and self.device_id and self.client_version):
            self._get_session_info()
            self._get_access_token()

        payload = {
            "client_data": {
                "client_version": self.client_version,
                "client_id": self.client_id,
                "js_sdk_data": {
                    "device_brand": "unknown",
                    "device_model": "unknown",
                    "os": "windows",
                    "os_version": "NT 10.0",
                    "device_id": self.device_id,
                    "device_type": "computer",
                },
            },
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}

        resp = self._session.post(
            "https://clienttoken.spotify.com/v1/clienttoken",
            json=payload,
            headers=headers,
        )
        resp.raise_for_status()

        data = resp.json()
        if data.get("response_type") == "RESPONSE_GRANTED_TOKEN_RESPONSE":
            self.client_token = data.get("granted_token", {}).get("token", "")
        else:
            logger.error(f"[spotiflac] Unexpected clienttoken response: {data}")
            raise RuntimeError("Spotify client token request did not return a granted token")

    def initialize(self, force: bool = False) -> None:
        if force:
            self.access_token = self.client_token = self.device_id = ""
            with contextlib.suppress(Exception):
                self._session.close()
            self._session = self._new_session(refresh=True)

        if force or not self.client_version or not self.device_id:
            self._get_session_info()

        if not self.access_token:
            self._get_access_token()

        if not self.client_token:
            self._get_client_token()

    def query(self, payload: dict[str, Any], retry: bool = True) -> dict[str, Any]:
        if not (self.access_token and self.client_token):
            self.initialize()

        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Client-Token": self.client_token,
            "Spotify-App-Version": self.client_version,
            "Content-Type": "application/json",
        }

        resp = self._session.post(SPOTIFY_GRAPHQL_URL, json=payload, headers=headers)
        logger.debug(f"[spotiflac] GraphQL status: {resp.status_code}")

        if resp.status_code == 401 and retry:
            logger.debug("[spotiflac] Token expired. Renewing...")
            self.initialize(force=True)
            return self.query(payload, retry=False)

        if resp.status_code != 200:
            logger.error(f"[spotiflac] GraphQL query failed: HTTP {resp.status_code} | {resp.text[:500]}")
            if resp.status_code == 412:
                try:
                    return resp.json()
                except Exception:
                    return {"error": resp.text}
            resp.raise_for_status()

        return resp.json()

    def close(self) -> None:
        self._session.close()


def base64_b64decode(s: str) -> bytes:
    return base64.b64decode(s)


def cast_str(val: Any) -> str:
    return val if isinstance(val, str) else ""


class SpotiflacClient:
    """Client for exploring and scraping the Spotify catalog.

    Uses Spotify's internal Web Player API (GraphQL v2 on
    api-partner.spotify.com) instead of HTML scraping, so Cloudflare/Turnstile
    bypass is not needed for metadata operations.
    """

    def __init__(self, timeout: int = 15) -> None:
        self.timeout = timeout
        self.auth = SpotifyAuth(timeout=timeout)

    def close(self) -> None:
        self.auth.close()

    # ------------------------------------------------------------------ #
    # Search
    # ------------------------------------------------------------------ #

    def _search_payload(self, query: str, limit: int, offset: int = 0) -> dict:
        return {
            "operationName": "searchDesktop",
            "variables": {
                "searchTerm": query,
                "offset": offset,
                "limit": limit,
                "numberOfTopResults": 5,
                "includeAudiobooks": True,
                "includeArtistHasConcertsField": False,
                "includePreReleases": True,
                "includeAuthors": False,
            },
            "extensions": {
                "persistedQuery": {"version": 1, "sha256Hash": _HASH_SEARCH},
            },
        }

    def _parse_tracks(self, items: list) -> list[dict]:
        results = []
        for item in items:
            t = _dig(item, "item", "data")
            if not t.get("id"):
                continue
            album = _dig(t, "albumOfTrack")
            results.append(
                {
                    "id": t["id"],
                    "title": _name(t, "Unknown"),
                    "artist": {"name": _join_artists(t.get("artists"))},
                    "album": {"name": _name(album, "Unknown")},
                    "duration": _safe_duration_ms(t.get("duration")) // 1000,
                    "image": _best_cover(_dig(album, "coverArt")),
                    "url": _track_url(t["id"]),
                }
            )
        return results

    def _parse_albums(self, items: list) -> list[dict]:
        results = []
        for item in items:
            node = item.get("data") or _dig(item, "item", "data")
            node_id = _node_id(node)
            if not node_id:
                continue
            results.append(
                {
                    "id": node_id,
                    "type": "album",
                    "name": node.get("name") or _name(_dig(node, "profile"), "Unknown"),
                    "url": f"https://open.spotify.com/album/{node_id}",
                    "artist": {"name": _join_artists(node.get("artists"))},
                    "year": _iso_date(node),
                    "image": _best_cover(_dig(node, "coverArt")),
                    "total_tracks": int(
                        node.get("totalTracks")
                        or _dig(node, "tracks", "totalCount")
                        or _dig(node, "tracksV2", "totalCount")
                        or 0
                    ),
                }
            )
        return results

    def search_async(self, query: str, limit: int = 20) -> dict[str, list]:
        try:
            data = self.auth.query(self._search_payload(query, limit))
            search_v2 = _dig(data, "data", "searchV2")
        except Exception as e:
            logger.debug(f"[spotiflac] Search error: {e}")
            return {"tracks": [], "albums": []}

        tracks_data = search_v2.get("tracksV2") or search_v2.get("tracks") or {}
        albums_data = search_v2.get("albumsV2") or search_v2.get("albums") or {}

        return {
            "tracks": self._parse_tracks(tracks_data.get("items") or []),
            "albums": self._parse_albums(albums_data.get("items") or []),
        }

    def search_songs(self, query: str, limit: int = 25) -> list[dict]:
        return self.search_async(query, limit=limit).get("tracks", [])

    # ------------------------------------------------------------------ #
    # Single track
    # ------------------------------------------------------------------ #

    def get_track(self, track_id: str) -> dict | None:
        """Metadata for one track: title, artists, album, cover, duration, track number."""
        payload = {
            "operationName": "getTrack",
            "variables": {"uri": f"spotify:track:{track_id}", "locale": ""},
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": _HASH_GET_TRACK,
                },
            },
        }
        try:
            union = _dig(self.auth.query(payload), "data", "trackUnion")
        except Exception as e:
            logger.exception(f"[spotiflac] get_track failed for {track_id}: {e}")
            return None

        if not union:
            return None

        artists = [
            name
            for section in ("firstArtist", "otherArtists")
            for node in ((union.get(section) or {}).get("items") or [])
            if (name := _name((node or {}).get("profile") or {}, ""))
        ]
        album = union.get("albumOfTrack") or {}
        return {
            "id": union.get("id") or track_id,
            "title": _name(union, track_id),
            "artists": artists,
            "album": _name(album, ""),
            "album_id": _node_id(album) or "",
            "year": str(_dig(album, "date").get("year") or ""),
            "duration_seconds": int(_safe_duration_ms(union.get("duration")) / 1000) or None,
            "track_number": union.get("trackNumber"),
            "image": _best_cover(_dig(album, "coverArt")),
        }

    # ------------------------------------------------------------------ #
    # Playlist tracks
    # ------------------------------------------------------------------ #

    def get_playlist_tracks(self, playlist_id: str) -> list[dict]:
        """Every track of a public playlist.

        Prefers the paginated ``fetchPlaylistContents`` GraphQL query because the
        public embed page only exposes the first 100 entries; the embed is kept
        as a fallback when the query fails.
        """
        tracks = self._playlist_tracks_graphql(playlist_id)
        if tracks:
            logger.debug(f"[spotiflac] playlist {playlist_id}: {len(tracks)} tracks (graphql)")
            return tracks
        return self._playlist_tracks_embed(playlist_id)

    def _playlist_tracks_graphql(self, playlist_id: str) -> list[dict]:
        """Paginated playlist contents (no 100-track cap)."""
        tracks: list[dict] = []
        offset = 0
        limit = 100
        total = None

        while True:
            payload = {
                "operationName": "fetchPlaylistContents",
                "variables": {
                    "uri": f"spotify:playlist:{playlist_id}",
                    "offset": offset,
                    "limit": limit,
                },
                "extensions": {
                    "persistedQuery": {
                        "version": 1,
                        "sha256Hash": _HASH_FETCH_PLAYLIST,
                    },
                },
            }
            try:
                data = self.auth.query(payload)
            except Exception as e:
                logger.debug(f"[spotiflac] playlist graphql failed for {playlist_id}: {e}")
                return []

            playlist = _dig(data, "data", "playlistV2")
            if not playlist:
                return []

            content = playlist.get("content") or {}
            items = content.get("items") or []
            total = content.get("totalCount") or total or 0

            for entry in items:
                node = _dig(entry, "itemV2", "data")
                track_id = _node_id(node)
                if not track_id:
                    continue

                album = node.get("albumOfTrack") or {}
                artists = _join_artists(album.get("artists")) or _join_artists(node.get("artists"))
                tracks.append(
                    {
                        "id": track_id,
                        "title": _name(node, "Unknown Track"),
                        "artist": {"name": artists},
                        "album": {"name": _name(album, "")},
                        "duration": _safe_duration_ms(node.get("duration")) // 1000,
                        "image": _best_cover(album.get("coverArt")),
                        "url": _track_url(track_id),
                    }
                )

            offset += len(items)
            if not items or (total and offset >= total):
                break

        return tracks

    def _playlist_tracks_embed(self, playlist_id: str) -> list[dict]:
        """Fallback: tracks exposed by the public embed payload (max 100)."""
        url = f"https://open.spotify.com/embed/playlist/{playlist_id}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36",
            "Accept-Language": "it-IT,it;q=0.9",
        }

        try:
            response = httpx.get(url, headers=headers, timeout=30)
            match = re.search(
                r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                response.text,
                re.S,
            )
            if not match:
                logger.warning(f"[spotiflac] playlist embed payload missing for {playlist_id}")
                return []
            payload = json.loads(match.group(1))
            entity = (((payload.get("props") or {}).get("pageProps") or {}).get("state") or {}).get("data", {}).get(
                "entity"
            ) or {}
        except Exception as e:
            logger.exception(f"[spotiflac] get_playlist_tracks failed for {playlist_id}: {e}")
            return []

        tracks = []
        for item in entity.get("trackList") or []:
            uri = str(item.get("uri") or "")
            if not uri.startswith("spotify:track:"):
                continue
            track_id = uri.rsplit(":", 1)[-1]
            tracks.append(
                {
                    "id": track_id,
                    "title": item.get("title") or "Unknown Track",
                    "artist": {"name": item.get("subtitle") or ""},
                    "duration": int((item.get("duration") or 0) / 1000),
                    "url": _track_url(track_id),
                    "image": "",
                }
            )

        if len(tracks) >= 100:
            logger.warning(
                f"[spotiflac] playlist {playlist_id}: the public embed returns at most 100 tracks, "
                "the playlist may be longer"
            )
        logger.debug(f"[spotiflac] playlist {playlist_id}: {len(tracks)} tracks")
        return tracks

    # ------------------------------------------------------------------ #
    # Album tracks
    # ------------------------------------------------------------------ #

    def get_album_tracks(self, album_id: str) -> list[dict]:
        tracks: list[dict] = []
        try:
            payload = {
                "operationName": "getAlbum",
                "variables": {
                    "uri": f"spotify:album:{album_id}",
                    "locale": "",
                    "offset": 0,
                    "limit": 1000,
                },
                "extensions": {
                    "persistedQuery": {
                        "version": 1,
                        "sha256Hash": _HASH_GET_ALBUM,
                    },
                },
            }
            data = self.auth.query(payload)
            album_union = _dig(data, "data", "albumUnion")
            if not album_union:
                logger.warning(f"[spotiflac] No album data for {album_id}")
                return tracks

            album_name = _name(album_union, "Unknown Album")
            cover = _best_cover(_dig(album_union, "coverArt"))

            tracks_v2 = _dig(album_union, "tracksV2")
            items = tracks_v2.get("items") or []
            total_count = tracks_v2.get("totalCount", 0)

            all_items = list(items)
            offset = 1000
            while len(all_items) < total_count:
                payload["variables"]["offset"] = offset
                data = self.auth.query(payload)
                au = _dig(data, "data", "albumUnion")
                tv2 = _dig(au, "tracksV2")
                more_items = tv2.get("items") or []
                if not more_items:
                    break
                all_items.extend(more_items)
                if len(more_items) < 1000:
                    break
                offset += 1000

            for item in all_items:
                track_node = _dig(item, "track")
                track_id = _node_id(track_node)
                if not track_id:
                    continue

                tracks.append(
                    {
                        "id": track_id,
                        "title": _name(track_node, "Unknown"),
                        "artist": {
                            "name": _join_artists(track_node.get("artists"))
                            or _join_artists(album_union.get("artists"))
                        },
                        "album": {"name": album_name},
                        "duration": _safe_duration_ms(track_node.get("duration")) // 1000,
                        "image": cover,
                        "url": _track_url(track_id),
                    }
                )
        except Exception as e:
            logger.exception(f"[spotiflac] get_album_tracks failed for {album_id}: {e}")
        return tracks


client = SpotiflacClient()
