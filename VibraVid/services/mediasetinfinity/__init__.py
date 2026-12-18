# 21.05.24

import logging
import re

from rich.console import Console

from VibraVid.services._base import Entries, EntriesManager, site_constants
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager, disk_cache
from VibraVid.utils.http_client import check_region_availability, create_client, get_userAgent
from VibraVid.utils.scope import current_scope

from . import client as mediaset_client
from .client import get_client, get_metadata_by_guid
from .downloader import download_film, download_series
from .regions import DEFAULT_REGION, REGIONS, get_region, region_conf

indice = 2
_useFor = "Film_Serie"
_region = ["IT", "ES"]
_service = {"label": "Mediaset Infinity"}
console = Console()
logger = logging.getLogger(__name__)
entries_manager = EntriesManager()
table_show_manager = TVShowManager()

_SERIES_ID_RE = re.compile(r"(SE\d+)")
_FILM_ID_RE = re.compile(r"(F\d{6,})")
_ES_CONTENT_ID_RE = re.compile(r'"?app-reference-id"?[^M]{0,40}(M\d{10,})')
_ES_FINDER_ID_RE = re.compile(r"finder/esp/(M\d{10,})")

_FEED_SEARCH_LIMIT = 24
_FEED_SEARCH_FIELDS = "guid,title,year,programType,thumbnails,mediasetprogram$pageUrl"
_FEED_SEARCH_SOURCES = (
    ("mediaset-prod-all-series-v2", "tv", "series"),
    ("mediaset-prod-all-programs-v2", "film", "movie"),
)
_FEED_IMAGE_KEYS = ("image_vertical-264x396", "image_vertical-192x288", "image_vertical-168x252")


def register_cli_args(parser) -> list:
    """Register CLI options."""
    group = parser.add_argument_group("Mediaset Infinity IT/ES options")
    group.add_argument("--url", dest="url", default=None, metavar="URL", help="Mediaset Infinity title URL.")
    group.add_argument("--country", dest="country", default="it", choices=["it", "es"])
    group.add_argument("--disable", dest="disable_filters", action="store_true", help="Disable the 10-minute duration filter and the BAD_WORDS category filter.",)
    group.add_argument("--categories", dest="categories", default=None, metavar="NAMES", help="Keep only these categories, comma separated, case-insensitive partial match (e.g. daytime,primetime). Also lifts the BAD_WORDS filter for them.")
    return ["url", "country", "disable_filters", "categories"]


def interactive_login_available(options: dict) -> bool:
    """Only regions with a TV code login (Italy) get 'Log in / pair device'."""
    country = str((options or {}).get("country") or DEFAULT_REGION).strip().lower()
    return bool(REGIONS.get(country, REGIONS[DEFAULT_REGION]).get("tv_login_url"))


def active_login_kind() -> str | None:
    """Return 'tv' when Mediaset Infinity has an active cached TV session."""
    conf = region_conf()
    login_key = conf.get("login_key")
    if disk_cache.get_active_login("mediasetinfinity") == "tv":
        return "tv"
    if login_key and disk_cache.load("mediasetinfinity", f"{login_key}_session"):
        return "tv"
    return None


def interactive_login() -> bool:
    """Log in now with the TV code ('Log in / pair device' in the web GUI / TUI) in the region of --country (only Italy has one)."""
    conf = region_conf()
    was_tv = disk_cache.get_active_login("mediasetinfinity") == "tv"
    logged_in = False
    if not conf.get("tv_login_url"):
        raise RuntimeError(f"Mediaset Infinity {get_region().upper()} has no TV code login")

    if not was_tv:
        disk_cache.set_active_login("mediasetinfinity", "tv")
    mediaset_client._api_by_region.pop((get_region(), current_scope()), None)  # a new client logs in again
    try:
        logged_in = not get_client().is_anonymous
    finally:
        if logged_in:
            disk_cache.set_active_login("mediasetinfinity", "tv")
            console.print("[cyan][+][/cyan] [white]Active session set to TV (saved in cache)[/white]")
        elif not was_tv:  # failed or cancelled: restore previous cache state
            disk_cache.set_active_login("mediasetinfinity", None)
            mediaset_client._api_by_region.pop((get_region(), current_scope()), None)
    return logged_in


def _resolve_es_url(url: str):
    """Resolve a mediasetinfinity.es /player/ (or video) URL to a single downloadable item."""
    try:
        with create_client() as client:
            resp = client.get(url, headers={"user-agent": get_userAgent()})
            resp.raise_for_status()
            html = resp.text
    except Exception as e:
        console.print(f"[red]Failed to fetch ES page: {e}")
        return None

    m = _ES_CONTENT_ID_RE.search(html) or _ES_FINDER_ID_RE.search(html)
    if not m:
        console.print("[red]Could not extract ES content id (M...) from the page. Make sure it is a /player/ URL.")
        return None
    content_id = m.group(1)

    title_match = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    name = title_match.group(1).strip() if title_match else content_id
    name = re.sub(r"\s+Video$", "", name)  # trailing " Video" on ES player titles

    console.print(f"[cyan]Detected ES content from URL: [green]{name} [white]({content_id})")
    return {"id": content_id, "name": name, "type": "film", "url": url, "year": "9999"}


def _resolve_url_to_item(url: str):
    """Resolve a Mediaset Infinity URL to an item dict (region-aware)."""
    if get_region() == "es":
        return _resolve_es_url(url)

    series_match = _SERIES_ID_RE.search(url)
    if series_match:
        serie_id = series_match.group(1)
        entry = get_metadata_by_guid(serie_id, "mediaset-prod-all-series-v2")
        name = entry.get("title") if entry else serie_id
        year = str(entry.get("year")) if entry and entry.get("year") else "9999"
        return {"id": serie_id, "name": name, "type": "tv", "url": url, "year": year}

    film_match = _FILM_ID_RE.search(url)
    if film_match:
        film_id = film_match.group(1)
        entry = get_metadata_by_guid(film_id, "mediaset-prod-all-programs-v2")
        if not entry:
            console.print(f"[red]Could not resolve film metadata for id '{film_id}'")
            return None
        name = entry.get("title", film_id)
        year = str(entry.get("year")) if entry.get("year") else "9999"
        console.print(f"[cyan]Detected film from URL: [green]{name}")
        return {"id": film_id, "name": name, "type": "film", "url": url, "year": year}

    # No SE.../F... id in the URL: it is likely a brand/landing (browse) page.
    # Signalled by returning None; the caller falls back to browse resolution.
    return None


def _feed_query(base_url: str, feed: str, query: str) -> list:
    """Query one public ThePlatform catalog feed, retrying with a prefix wildcard."""
    headers = {"user-agent": get_userAgent()}
    params = {"range": f"1-{_FEED_SEARCH_LIMIT}", "fields": _FEED_SEARCH_FIELDS}
    terms = [query] if query.endswith("*") else [query, f"{query}*"]

    for term in terms:
        try:
            with create_client(headers=headers) as client:
                response = client.get(f"{base_url}/{feed}", params={**params, "q": term})
                response.raise_for_status()
                entries = response.json().get("entries") or []
        except Exception as e:
            logger.debug(f"Feed search failed for '{term}' on {feed}: {e}")
            entries = []
        if entries:
            return entries
    return []


def _feed_search(query: str) -> int:
    """Search the public ThePlatform catalog feeds."""
    if get_region() != "it":
        return 0

    conf = region_conf()
    base_url = f"https://feed.entertainment.tv.theplatform.eu/f/{conf['feed_public_id']}"
    seen = set()

    for feed, item_type, program_type in _FEED_SEARCH_SOURCES:
        for item in _feed_query(base_url, feed, query):
            if item.get("programType") != program_type:
                continue
            guid = item.get("guid")
            if not guid or guid in seen:
                continue
            seen.add(guid)

            thumbnails = item.get("thumbnails") or {}
            image = next(
                (thumbnails[key].get("url", "") for key in _FEED_IMAGE_KEYS if thumbnails.get(key, {}).get("url")),
                "",
            )
            page_url = item.get("mediasetprogram$pageUrl") or ""
            if page_url.startswith("//"):
                page_url = f"https:{page_url}"

            entries_manager.add(
                Entries(
                    id=guid,
                    name=item.get("title", ""),
                    type=item_type,
                    image=image,
                    year=item.get("year") or None,
                    url=page_url or guid,
                )
            )

    return len(entries_manager)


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

    if not check_region_availability(_region, site_constants.SITE_NAME):
        return 0

    conf = region_conf()
    if get_region() == "it":
        found = _feed_search(query)
        if found:
            return found

    api = get_client()
    if not api.getHash256():
        console.print("[yellow]Search not available for this region; use --url instead.")
        return 0

    search_url = conf["graphql_url"]
    console.print(f"[cyan]Search url: [yellow]{search_url}")

    params = {
        "extensions": f'{{"persistedQuery":{{"version":1,"sha256Hash":"{api.getHash256()}"}}}}',
        "variables": f'{{"first":10,"property":"search","query":"{query}","uxReference":"filteredSearch"}}',
    }
    try:
        with create_client(headers=api.generate_request_headers()) as client:
            response = client.get(search_url, params=params)
        response.raise_for_status()
    except Exception as e:
        console.print(f"[red]Site: {site_constants.SITE_NAME}, request search error: {e}")
        return 0

    resp_json = response.json()
    try:
        items = resp_json["data"]["getSearchPage"]["areaContainersConnection"]["areaContainers"][0]["areas"][0][
            "sections"
        ][0]["collections"][0]["itemsConnection"]["items"]
    except (TypeError, KeyError, IndexError):
        console.print("[yellow]No search results.")
        return 0

    image_base_url = "https://img-prod-api2.mediasetplay.mediaset.it/api/images"
    for item in items:
        try:
            is_series = (
                item.get("__typename") == "SeriesItem"
                or item.get("cardLink", {}).get("referenceType") == "series"
                or bool(item.get("seasons"))
            )
            item_type = "tv" if is_series else "film"
        except Exception:
            break

        # Skip non-playable catalog/landing cards: these come back as GenericItem
        if not item.get("guid"):
            continue

        date = item.get("year") or None

        vertical_image = None
        for img in item.get("cardImages", []):
            if img.get("sourceType") == "image_vertical" or img.get("type") == "image_vertical":
                vertical_image = img
                break
        image_url = ""
        if vertical_image:
            image_url = f"{image_base_url}/{vertical_image.get('engine', 'mse')}/v5/{conf['image_region']}/{vertical_image.get('id', '')}/image_vertical/300/450"
            if vertical_image.get("r", ""):
                image_url += f"?r={vertical_image.get('r', '')}"

        entries_manager.add(
            Entries(
                id=item.get("guid", ""),
                name=item.get("cardTitle", "No Title"),
                type=item_type,
                image=image_url,
                year=date,
                url=item.get("cardLink", {}).get("value", ""),
            )
        )

    return len(entries_manager)


search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_film,
    download_series=download_series,
    resolve_url=_resolve_url_to_item,
)
