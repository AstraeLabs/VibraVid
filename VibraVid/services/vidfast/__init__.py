# 11.12.26

from rich.console import Console

from VibraVid.services._base import EntriesManager
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager

from .downloader import download_film, download_series
from .scrapper import search_vidfast

indice = 17
_useFor = "Film_Serie"
_service = {"label": "VidFast", "tmdb_tv": True}

console = Console()
entries_manager = EntriesManager()
table_show_manager = TVShowManager()


def register_cli_args(parser) -> list:
    """Register VidFast-specific CLI options."""
    group = parser.add_argument_group("VidFast options")
    group.add_argument(
        "--vidfast-server",
        dest="vidfast_server",
        default=None,
        help="Preferred VidFast server name (e.g. vRapid, vBlaze, Cobra, Bravo, Delta).",
    )
    return ["vidfast_server"]


def title_search(query: str) -> int:
    """
    Search for movies and TV series on VidFast (by title, IMDb/TMDB ID, or VidFast URL).

    Parameters:
        query (str): Search query, ID (e.g. tt0137523, movie:550, tv:1399), or VidFast URL.

    Returns:
        int: Number of titles found.
    """
    entries_manager.clear()
    table_show_manager.clear()

    for media_item in search_vidfast(query):
        entries_manager.add(media_item)

    return len(entries_manager)


search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_film,
    download_series=download_series,
)
