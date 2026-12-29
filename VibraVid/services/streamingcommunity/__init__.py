# 25.12.26
#
# StreamingCommunity service, rewritten for the current platform (streaming-communityz.life,
# December 2026). The old Laravel/Inertia API (div#app data-page, x-inertia search) is gone:
# the site is now a Next.js app with a small JSON API.
#
#   search : GET {FULL_URL}/api/cerca?q=<query>      -> {"serie": [{id, tmdb_id, slug, title,
#                                                     year, media_type, poster_path, voto}]}
#   title  : GET {FULL_URL}/it/titles/<tmdb>-<slug> -> <meta name="mid"> (internal id) + the
#                                                     season list embedded in the page payload
#   player : GET {FULL_URL}/api/player?m=<mid>[&s&e]-> {"url": "https://v.vidxgo.co/<vid>"}
#
# "id" is the site's internal id (used by every /api/* endpoint), while the public title URLs
# carry the TMDB id. Audio languages are no longer separate catalogs: the HLS master embeds
# every audio track, so the native -sa/-ss filters apply to a single manifest.

import re

from rich.console import Console

from VibraVid.player.vidxgo import IMG_HOST
from VibraVid.services._base import Entries, EntriesManager, site_constants
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager
from VibraVid.utils.http_client import create_client, get_userAgent

from .downloader import download_film, download_series

indice = 0
_useFor = "Film_Serie"
_service = {"label": "StreamingCommunity", "tmdb_tv": True}
console = Console()
entries_manager = EntriesManager()
table_show_manager = TVShowManager()

_XHR_HEADERS = {
    "accept": "*/*",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}

# /it/titles/<tmdb_id>-<slug> (every language prefix works the same)
_TITLE_URL_RE = re.compile(r"/(?:[a-z]{2})?/titles/(\d+)-([a-z0-9-]+)/?", re.IGNORECASE)
_META_MID_RE = re.compile(r'<meta name="mid" content="(\d+)"')
_OG_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_OG_TYPE_RE = re.compile(r'<meta property="og:type" content="([^"]*)"')
_OG_IMAGE_RE = re.compile(r'<meta property="og:image" content="([^"]*)"')
_TITLE_YEAR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)")


def register_cli_args(parser) -> list:
    """Register CLI options."""
    group = parser.add_argument_group("StreamingCommunity options")
    group.add_argument("--skip-ts", dest="skip_ts", action="store_true", help="Skip TS/CAM releases.")
    group.add_argument(
        "--url",
        dest="url",
        default=None,
        metavar="URL",
        help="Direct title URL (e.g. https://streaming-communityz.life/it/titles/224377-harry-potter).",
    )
    return ["skip_ts", "url"]


def _resolve_url_to_item(url: str):
    """Resolve a site title URL to a direct item (bypasses the search).

    Newly added titles are not always in the search index yet: with --url the title page
    itself provides everything (internal id, name, year, type, poster).
    """
    match = _TITLE_URL_RE.search(url)
    if not match:
        console.print("[red]Could not extract the title from the URL (expected .../titles/<id>-<slug>)")
        return None
    tmdb_id, slug = match.group(1), match.group(2)

    try:
        with create_client(headers={"user-agent": get_userAgent()}) as client:
            response = client.get(f"{site_constants.FULL_URL}/it/titles/{tmdb_id}-{slug}", timeout=20)
        response.raise_for_status()
        html = response.text
    except Exception as e:
        console.print(f"[red]Error opening the title page: {e}")
        return None

    mid = _META_MID_RE.search(html)
    if not mid:
        console.print("[red]The title page did not expose its internal id (mid)")
        return None

    name, year = slug, "9999"
    og_title = _OG_TITLE_RE.search(html)
    if og_title:
        title_match = _TITLE_YEAR_RE.match(og_title.group(1).split("|")[0].strip())
        if title_match:
            name, year = title_match.group(1).strip(), title_match.group(2)
        else:
            name = og_title.group(1).split("|")[0].strip()

    media_type = "movie"
    og_type = _OG_TYPE_RE.search(html)
    if og_type and "tv" in og_type.group(1).lower():
        media_type = "tv"

    image = None
    og_image = _OG_IMAGE_RE.search(html)
    if og_image:
        image = og_image.group(1)

    return {
        "id": int(mid.group(1)),
        "name": name,
        "type": media_type,
        "slug": slug,
        "year": year,
        "tmdb_id": tmdb_id,
        "image": image,
        "url": f"{site_constants.FULL_URL}/it/titles/{tmdb_id}-{slug}",
        "provider_language": "it",
        "catalog_languages": ["it"],
    }


def _effective_languages() -> list[str]:
    """Kept for the GUI import: the platform has a single catalog now."""
    return ["it"]


def title_search(query: str) -> int:
    """
    Search for titles via the site's JSON search API.

    Parameters:
        query (str): The query to search for.

    Returns:
        int: The number of titles found.
    """
    entries_manager.clear()
    entries_manager.search_warnings = []
    table_show_manager.clear()

    search_url = f"{site_constants.FULL_URL}/api/cerca?q={query}"
    console.print(f"[cyan]Search url: [yellow]{search_url}")

    try:
        with create_client(headers={"user-agent": get_userAgent()}) as client:
            response = client.get(
                search_url,
                headers={"user-agent": get_userAgent(), "referer": site_constants.FULL_URL + "/", **_XHR_HEADERS},
                timeout=20,
            )
        response.raise_for_status()
        results = (response.json() or {}).get("serie") or []
    except Exception as e:
        raise RuntimeError(f"StreamingCommunity search failed: {e}") from e

    added = 0
    for dict_title in results:
        try:
            title_id = dict_title.get("id")
            if title_id is None:
                continue

            poster_path = dict_title.get("poster_path") or ""
            image_url = f"{IMG_HOST}/t/p/w500{poster_path}" if poster_path else None
            year = dict_title.get("year")
            tmdb_id = dict_title.get("tmdb_id")

            entries_manager.add(
                Entries(
                    id=title_id,
                    slug=dict_title.get("slug"),
                    name=dict_title.get("title"),
                    type=dict_title.get("media_type"),
                    image=image_url,
                    year=str(year) if year else "9999",
                    provider_language="it",
                    catalog_languages=["it"],
                    tmdb_id=str(tmdb_id) if tmdb_id else None,
                )
            )
            added += 1
        except Exception as e:
            console.print(f"[red]Error parsing a search entry: {e}")

    if not added:
        raise RuntimeError(
            "StreamingCommunity returned no results. Check the site (domain changes often) or the VPN/DNS connection."
        )
    return added


search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_film,
    download_series=download_series,
    resolve_url=_resolve_url_to_item,
)
