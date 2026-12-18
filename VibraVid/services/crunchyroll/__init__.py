# 16.03.25

import re

from rich.console import Console

from VibraVid.core.ui.pair_codes import can_pair
from VibraVid.services._base import Entries, EntriesManager, site_constants
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager, config_manager, disk_cache

from . import client as crunchyroll_client
from .client import CrunchyrollClient
from .downloader import download_film, download_series
from .scrapper import GetSerieInfo

indice = 5
_useFor = "Anime"
_service = {"label": "Crunchyroll", "tmdb_tv": True, "login": "required"}
console = Console()
entries_manager = EntriesManager()
table_show_manager = TVShowManager()

_SERIES_ID_RE = re.compile(r"/series/([A-Z0-9]+)", re.IGNORECASE)


def register_cli_args(parser) -> list:
    """
    Register CLI options.
    """
    group = parser.add_argument_group("Crunchyroll options")
    group.add_argument("--url", dest="url", default=None, metavar="URL", help="Crunchyroll series URL.")
    return ["url"]


def _resolve_url_to_item(url: str):
    """Resolve a Crunchyroll series URL to an item dict"""
    match = _SERIES_ID_RE.search(url)
    if not match:
        console.print("[red]Could not extract series ID from URL (expected .../series/<ID>/...)")
        return None

    series_id = match.group(1)

    try:
        info = GetSerieInfo(series_id)
        info.collect_season()
        name = getattr(info, "series_name", None) or series_id
        info.close()
    except Exception as e:
        console.print(f"[red]Error resolving Crunchyroll URL: {e}")
        return None

    return {"id": series_id, "name": name, "type": "tv", "url": f"https://www.crunchyroll.com/series/{series_id}", "image": None}


def active_login_kind() -> str | None:
    """Return 'tv' when Crunchyroll has an active cached TV session."""
    if disk_cache.get_active_login("crunchyroll") == "tv":
        return "tv"
    cached_tv = disk_cache.load("crunchyroll", "token_tv")
    if isinstance(cached_tv, dict) and (cached_tv.get("access_token") or cached_tv.get("refresh_token")):
        return "tv"
    return None


def interactive_login() -> bool:
    """Log in now ('Log in / pair device' in the web GUI / TUI): saved TV session, else email/password, else the TV pair code."""
    crunchyroll_client._tv_code_failed = False
    client = CrunchyrollClient()
    try:
        if not client.use_tv:
            client._configure(use_tv=True)
        client._tv_authenticate()
    finally:
        client.close()

    disk_cache.set_active_login("crunchyroll", "tv")
    console.print("[cyan][+][/cyan] [white]Active session set to TV (saved in cache)[/white]")
    return True


def title_search(query: str) -> int:
    """
    Search for titles based on a search query.

    Parameters:
        query (str): The query to search for.

    Returns:
        int: The number of titles found.
    """
    entries_manager.clear()
    table_show_manager.clear()

    device_id = config_manager.login.get("crunchyroll", "device_id", default="")
    etp_rt = config_manager.login.get("crunchyroll", "etp_rt", default="")
    has_tv_login = bool(config_manager.login.get("crunchyroll", "email", default="") and config_manager.login.get("crunchyroll", "password", default=""))
    has_cache = any(
        isinstance(cached, dict) and (cached.get("access_token") or cached.get("refresh_token"))
        for cached in (disk_cache.load("crunchyroll", "token"), disk_cache.load("crunchyroll", "token_tv"))
    )
    if not (device_id or etp_rt or has_cache or has_tv_login or can_pair()):
        console.print("[yellow]\nWarning: Crunchyroll has no login (TV pair code with 'Log in / pair device', email/password or device_id/etp_rt), search will return no results for this site.\n")
        return 0

    client = CrunchyrollClient()
    try:
        client._ensure_token()
    except Exception as e:
        console.print(f"[red] Failed to authenticate with Crunchyroll: {e}")
        try:
            client.close()
        except Exception:
            pass
        return 0

    api_url = f"{client.api_base_url}/content/v2/discover/search"
    params = {
        "q": query,
        "n": 20,
        "type": "series,movie_listing",
        "ratings": "true",
        "locale": client.locale,
    }

    console.print(f"[cyan]Search url: [yellow]{api_url} [dim](locale {client.locale})")

    try:
        response = client.request(
            "GET",
            api_url,
            params=params,
            headers={"Referer": "https://www.crunchyroll.com/", "Origin": "https://www.crunchyroll.com"},
        )
        response.raise_for_status()
    except Exception as e:
        console.print(f"[red]Site: {site_constants.SITE_NAME}, request search error: {e}")
        return 0
    finally:
        client.close()

    data = response.json()
    seen_ids = set()

    # Parse results
    for block in data.get("data", []):
        block_type = block.get("type")
        if block_type not in ("series", "movie_listing", "top_results"):
            continue

        for item in block.get("items", []):
            item_id = item.get("id")
            if not item_id or item_id in seen_ids:
                continue

            seen_ids.add(item_id)
            tipo = None

            if item.get("type") == "movie_listing":
                tipo = "film"
            elif item.get("type") == "series":
                meta = item.get("series_metadata", {})

                # Heuristic: single episode series might be films
                if (
                    meta.get("episode_count") == 1
                    and meta.get("season_count", 1) == 1
                    and meta.get("series_launch_year")
                ):
                    description = item.get("description", "").lower()
                    if "film" in description or "movie" in description:
                        tipo = "film"
                    else:
                        tipo = "tv"
                else:
                    tipo = "tv"
            else:
                continue

            url = f"https://www.crunchyroll.com/series/{item_id}"
            title = item.get("title", "")

            # Get image
            poster_image = None
            list_image = item.get("images", {})
            if list_image:
                poster_wide = list_image.get("poster_wide")
                if poster_wide and len(poster_wide) > 0:
                    poster_image = poster_wide[0][-1].get("source")

            entries_manager.add(Entries(id=item_id, name=title, type=tipo, url=url, image=poster_image))

    return len(entries_manager)


search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_film,
    download_series=download_series,
    resolve_url=_resolve_url_to_item,
)
