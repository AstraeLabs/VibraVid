# 09.12.26

from rich.console import Console

from VibraVid.services._base import Entries, EntriesManager, site_constants
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager
from VibraVid.utils.http_client import check_region_availability

from .client import SUPPORTED_COUNTRIES, get_country, search_titles
from .downloader import download_film, download_series
from .scrapper import entry_kwargs_from_metadata, resolve_title

indice = 18
_useFor = "Film_Serie"
_service = {"label": "Plex", "tmdb_tv": True}
_region = list(SUPPORTED_COUNTRIES)
console = Console()
entries_manager = EntriesManager()
table_show_manager = TVShowManager()


def register_cli_args(parser) -> list[str]:
    """Register Plex CLI options."""
    group = parser.add_argument_group(f"{site_constants.SITE_NAME} options")
    group.add_argument(
        "--url",
        dest="url",
        default=None,
        metavar="URL",
        help="Plex title URL (https://watch.plex.tv/movie/<slug> or /show/<slug>).",
    )
    group.add_argument(
        "--protocol",
        dest="protocol",
        default="dash",
        choices=["dash", "hls"],
        help="Stream protocol (default: dash; Widevine-protected titles require a CDM).",
    )
    return ["url", "protocol"]


def _resolve_url_to_item(url: str) -> dict | None:
    """Resolve a Plex watch URL to a direct item."""
    item = resolve_title(url)
    if item:
        console.print(f"[cyan]Detected content: [green]{item.get('name')}")
    return item


def title_search(query: str) -> int:
    """Search free Plex AVOD titles and return the number of results."""
    entries_manager.clear()
    table_show_manager.clear()

    if get_country() not in _region and not check_region_availability(_region, site_constants.SITE_NAME):
        return 0

    query = (query or "").strip()
    if not query:
        return 0

    if "watch.plex.tv" in query:
        direct = _resolve_url_to_item(query)
        if direct:
            entries_manager.add(Entries(**direct))
        return len(entries_manager)

    console.print(f"[cyan]Searching for: [yellow]{query}")

    try:
        results = search_titles(query, limit=20)
    except Exception as e:
        console.print(f"[red]Site: {site_constants.SITE_NAME}, request search error: {e}")
        return 0

    for meta in results:
        try:
            if str(meta.get("type") or "").lower() not in ("movie", "show"):
                continue
            entries_manager.add(Entries(**entry_kwargs_from_metadata(meta)))

        except Exception as e:
            console.print(f"[yellow]Error parsing a title entry: {e}")

    return len(entries_manager)


search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_film,
    download_series=download_series,
    resolve_url=_resolve_url_to_item,
)
