# 25.12.26

"""VidXGo embed player resolution (StreamingCommunity player at v.vidxgo.co).

Flow, verified against streaming-communityz.life (December 2026):

  1. GET  {site}/api/player?m={mid}[&s={season}&e={episode}]   -> {"url": "https://v.vidxgo.co/{vid}"}
     (XHR-shaped headers: Referer of the site + Sec-Fetch-*)
  2. GET  https://v.vidxgo.co/{vid}                            -> HTML page whose inline scripts are
     base64+XOR obfuscated (var k='<key>', d=atob('<b64>'), charCode XOR, eval): decoding them yields
     PAGE_PS (a per-page token) and the external subtitle list.
  3. POST https://v.vidxgo.co/bt/{vid}[/s/e]  (X-Pt: PAGE_PS, X-Cs: <client id>)  -> {"b": <ticket>}
  4. GET  https://v.vidxgo.co/t/{vid}[/s/e]   (X-Bt: ticket, X-Cs, X-Opq: 1)     -> {"url": <manifest>,
     "expire": <epoch ms>}. The manifest URL is opaque: https://<cdn>/<code>/master.m3u8
  5. The manifest (and every segment) require Origin: https://v.vidxgo.co.

Segments are plain MPEG-TS (no #EXT-X-KEY at the time of writing). The client id (X-Cs) is a random
UUID the browser stores in localStorage ('cx_sid'); any UUID works.
"""

import base64
import logging
import re
import uuid

from VibraVid.utils.http_client import create_client, get_userAgent

logger = logging.getLogger(__name__)

# The embed host is stable across the site's domain rotations; only the site domain moves.
EMBED_HOST = "https://v.vidxgo.co"
IMG_HOST = "https://img.streaming-communityz.cc"

_XHR = {
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
    "accept": "*/*",
}

_IFRAME = {
    "sec-fetch-site": "cross-site",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "iframe",
}

_OBFUSCATED = re.compile(r"var k='([0-9a-f]{6,12})',d=atob\('([A-Za-z0-9+/=]+)'\)")
_PAGE_PS = re.compile(r'PAGE_PS\s*=\s*"([^"]+)"')
_EXTERNAL_SUBS = re.compile(r"__EXTERNAL_SUBS\s*=\s*(\[.*?\])\s*;", re.S)


def decode_embed_scripts(html: str) -> list[str]:
    """Decode the base64+XOR obfuscated inline scripts of a vidxgo page."""
    decoded = []
    for match in _OBFUSCATED.finditer(html):
        key, b64 = match.group(1), match.group(2)
        try:
            data = base64.b64decode(b64)
            decoded.append(bytes(c ^ ord(key[i % len(key)]) for i, c in enumerate(data)).decode("utf-8", "r"))
        except Exception as e:
            logger.debug(f"Could not decode a vidxgo script chunk: {e}")
    return decoded


class VidXGoSource:
    """Resolve a StreamingCommunity title to its HLS master playlist via the vidxgo player."""

    def __init__(self, site_url: str, media_id, season: int | None = None, episode: int | None = None):
        self.site_url = site_url.rstrip("/")
        self.media_id = media_id
        self.season = season
        self.episode = episode
        self.client_id = str(uuid.uuid4())
        self.playlist = None
        self.expire = 0
        self.subs: list[dict] = []
        # Headers the CDN requires on the manifest and on every segment.
        self.headers = {
            "user-agent": get_userAgent(),
            "origin": EMBED_HOST,
            "referer": EMBED_HOST + "/",
            "sec-fetch-site": "cross-site",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }

    # ── Step 1: the site's player API returns the vidxgo embed URL ──────────
    def _get_embed_url(self, client) -> str:
        params = f"m={self.media_id}"
        if self.season is not None:
            params += f"&s={self.season}"
        if self.episode is not None:
            params += f"&e={self.episode}"
        headers = {
            "user-agent": get_userAgent(),
            "referer": self.site_url + "/",
            "accept": "*/*",
            **_XHR,
        }
        response = client.get(f"{self.site_url}/api/player?{params}", headers=headers, timeout=20)
        response.raise_for_status()
        embed_url = (response.json() or {}).get("url")
        if not embed_url:
            raise ValueError("The site's player API returned no embed url")
        return embed_url

    # ── Steps 2-4: page token, ticket, manifest url ──────────────────────────
    def _get_manifest_url(self, client, embed_url: str) -> tuple[str, int]:
        page_headers = {"user-agent": get_userAgent(), "referer": self.site_url + "/", **_IFRAME}
        page = client.get(embed_url, headers=page_headers, timeout=20)
        page.raise_for_status()

        page_ps = None
        for script in decode_embed_scripts(page.text):
            if page_ps is None:
                match = _PAGE_PS.search(script)
                if match:
                    page_ps = match.group(1)
            if not self.subs:
                match = _EXTERNAL_SUBS.search(script)
                if match:
                    self._parse_subs(match.group(1))

        if not page_ps:
            raise ValueError("Could not decode the player page token (PAGE_PS)")

        # Kept for refresh_manifest(): the ticket+token exchange can be repeated with them.
        self._embed_url = embed_url
        self._page_ps = page_ps

        vid = embed_url.rstrip("/").rsplit("/", 1)[-1]
        suffix = ""
        if self.season is not None and self.episode is not None:
            suffix = f"/{self.season}/{self.episode}"

        ticket_headers = {
            "user-agent": get_userAgent(),
            "referer": embed_url,
            "x-pt": page_ps,
            "x-cs": self.client_id,
        }
        ticket = client.post(f"{EMBED_HOST}/bt/{vid}{suffix}", headers=ticket_headers, timeout=20)
        ticket.raise_for_status()
        ticket_id = (ticket.json() or {}).get("b")

        token_headers = {
            "user-agent": get_userAgent(),
            "referer": embed_url,
            "x-cs": self.client_id,
            "x-opq": "1",
            **_XHR,
        }
        if ticket_id:
            token_headers["x-bt"] = ticket_id
        else:
            token_headers["x-pt"] = page_ps

        token = client.get(f"{EMBED_HOST}/t/{vid}{suffix}", headers=token_headers, timeout=20)
        token.raise_for_status()
        data = token.json() or {}
        manifest_url = data.get("url")
        if not manifest_url:
            raise ValueError(f"The player returned no manifest: {str(data)[:120]}")
        return manifest_url, int(data.get("expire") or 0)

    def _parse_subs(self, raw: str) -> None:
        try:
            import json

            for sub in json.loads(raw):
                url = sub.get("url") or ""
                if url.startswith("/"):
                    url = EMBED_HOST + url
                self.subs.append({"lang": sub.get("lang"), "forced": bool(sub.get("forced")), "url": url})
        except Exception as e:
            logger.debug(f"Could not parse the subtitle list: {e}")

    # ── Public API ───────────────────────────────────────────────────────────
    def resolve(self, season: int | None = None, episode: int | None = None) -> tuple[str | None, dict]:
        """Resolve the HLS master playlist for this title (or episode).

        Returns (playlist_url, headers) — headers must be used for the manifest and the segments.
        """
        if season is not None:
            self.season = season
        if episode is not None:
            self.episode = episode
        with create_client(headers={"user-agent": get_userAgent()}) as client:
            embed_url = self._get_embed_url(client)
            logger.info(f"VidXGo embed: {embed_url}")
            self.playlist, self.expire = self._get_manifest_url(client, embed_url)
        logger.info(f"VidXGo manifest: {self.playlist}")
        return self.playlist, self.headers

    def refresh_manifest(self) -> str | None:
        """Fresh manifest URL for HLS_Downloader's manifest_refresh_fn (the token expires
        after ~4-5 minutes, long downloads need one re-sign per expiry window).

        Reuses the embed URL and the page token resolved by the first resolve() and only
        repeats the ticket+token exchange. Returns None on failure (the downloader keeps
        the previous URL).
        """
        if not getattr(self, "_embed_url", None) or not getattr(self, "_page_ps", None):
            return None
        try:
            with create_client(headers={"user-agent": get_userAgent()}) as client:
                self.playlist, self.expire = self._get_manifest_url(client, self._embed_url)
            logger.info(f"VidXGo manifest refreshed: {self.playlist}")
            return self.playlist
        except Exception as e:
            logger.warning(f"VidXGo token refresh failed: {e}")
            return None

    def get_playlist(self) -> str | None:
        return self.playlist
