# 16.10.26
# By @Syncs-Luca98

import logging
import re
from urllib.parse import parse_qs, urlsplit

from rich.console import Console

from VibraVid.core.downloader import YTDLPDownloader
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services._base import Entries, EntriesManager
from VibraVid.services._base.site_search_manager import base_process_search_result, make_search_entrypoints
from VibraVid.utils import TVShowManager

from .downloader import download_video

indice = 15
_useFor = "Film_Serie"
_service = {"label": "YouTube"}
console = Console()
logger = logging.getLogger(__name__)
entries_manager = EntriesManager()
table_show_manager = TVShowManager()

_SEARCH_LIMIT = 25
_LIST_LIMIT = 200
_LIST_TIMEOUT = 180
_VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/)([\w-]{11})")
_SCHEMELESS_LINK_RE = re.compile(r"^(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/", re.IGNORECASE)
_CHANNEL_PATH_RE = re.compile(r"^/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)(?:/(videos|shorts|streams))?/?$", re.IGNORECASE)
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def register_cli_args(parser) -> list:
    """Register CLI options."""
    group = parser.add_argument_group("YouTube options")
    group.add_argument("--url", dest="url", default=None, metavar="URL", help="YouTube link: a video (watch, youtu.be, shorts, live) is downloaded directly, a playlist or a channel lists its videos to pick from. A link given to -s works the same way.")
    return ["url"]


def _as_link(text: str) -> str | None:
    """*text* as an https link when it is one (``youtu.be/...`` without the scheme included), else None: a text search."""
    link = (text or "").strip()
    if link.lower().startswith(("http://", "https://")):
        return link
    if _SCHEMELESS_LINK_RE.match(link):
        return f"https://{link}"
    return None


def _is_youtube(link: str) -> bool:
    host = (urlsplit(link).hostname or "").lower()
    return any(host == name or host.endswith(f".{name}") for name in _YOUTUBE_HOSTS)


def _list_url(link: str) -> str | None:
    """The playlist or channel videos *link* points to, as the URL yt-dlp lists; None when it is neither."""
    parts = urlsplit(link)
    playlist = parse_qs(parts.query).get("list", [""])[0]
    channel = _CHANNEL_PATH_RE.match(parts.path or "")
    if playlist:
        return f"https://www.youtube.com/playlist?list={playlist}"
    if channel:
        return f"https://www.youtube.com/{channel[1]}/{(channel[2] or 'videos').lower()}"
    return None


def _video_from_info(entry: dict, uploader: str = "") -> dict | None:
    """Normalise one yt-dlp video object (search result, playlist entry or single video) to the fields used here; *uploader* when the entry has none (a channel's own list)."""
    video_id = entry.get("id") if entry else None
    if not video_id:
        return None
    return {
        "id": video_id,
        "title": entry.get("title") or "Unknown",
        "uploader": entry.get("uploader") or entry.get("channel") or uploader or "Unknown",
        "duration": entry.get("duration") or 0,
        "thumbnail": entry.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
        "url": f"https://www.youtube.com/watch?v={video_id}",
    }


def _video_entry(video: dict) -> Entries:
    entry = Entries(
        id=video["id"],
        name=f"{video['uploader']} - {video['title']}" if video["uploader"] else video["title"],
        type="film",
        year="",
        image=video["thumbnail"],
        url=video["url"],
    )
    entry.title = video["title"]
    entry.artist = video["uploader"]
    entry.duration_seconds = video["duration"] or None
    return entry


def _video(video_id: str) -> dict | None:
    # Only the video: a `&list=` in the link must not turn the lookup into a playlist listing.
    info = YTDLPDownloader.extract_info(f"https://www.youtube.com/watch?v={video_id}")
    return _video_from_info(info) if info else None


def _resolve_url_to_item(url: str) -> dict | None:
    """Resolve a YouTube video link (watch, youtu.be, shorts, embed, live) to a direct item dict; None for anything else (a playlist or channel is listed by the search)."""
    link = _as_link(url) or ""
    match = _VIDEO_ID_RE.search(link) if _is_youtube(link) else None
    video = _video(match.group(1)) if match else None
    if not match:
        return None
    if not video:
        console.print(f"[red]Could not read the YouTube video: {url}")
        return None
    return _video_entry(video).to_dict()


def _list_videos(list_url: str) -> list[dict]:
    """The videos of a playlist or channel, in their order (the first ``_LIST_LIMIT``)."""
    info = YTDLPDownloader.extract_info(list_url, timeout=_LIST_TIMEOUT, playlist_end=_LIST_LIMIT)
    owner = (info or {}).get("uploader") or (info or {}).get("channel") or ""
    videos = [video for video in (_video_from_info(entry, owner) for entry in (info or {}).get("entries") or []) if video]
    if info is None:
        console.print(f"[red]Could not read the YouTube list: {list_url}")
    return videos[:_LIST_LIMIT]


def _videos_of_link(link: str) -> list[dict]:
    """A video link gives that video, a playlist or channel link its videos."""
    match = _VIDEO_ID_RE.search(link)
    list_url = _list_url(link)
    if not _is_youtube(link):
        console.print(f"[red]Not a YouTube link: {link}")
        return []
    if match:
        video = _video(match.group(1))
        if not video:
            console.print(f"[red]Could not read the YouTube video: {link}")
        return [video] if video else []
    if list_url:
        return _list_videos(list_url)

    console.print(f"[red]This YouTube link is not a video, a playlist or a channel: {link}")
    return []


def _search_youtube(query: str, limit: int = _SEARCH_LIMIT) -> list[dict]:
    """Search YouTube with the managed yt-dlp binary (ytsearch)."""
    info = YTDLPDownloader.extract_info(f"ytsearch{limit}:{query}")
    if not info:
        return []

    items = [video for video in map(_video_from_info, info.get("entries") or []) if video]
    return items[:limit]


def title_search(query: str) -> int:
    """Search YouTube for videos; a link gives its video, or the videos of its playlist or channel in their order."""
    link = _as_link(query)
    entries_manager.clear()
    table_show_manager.clear()

    try:
        results = _search_youtube(query) if link is None else _videos_of_link(link)
    except Exception as e:
        logger.exception(f"[youtube] Search failed for {query!r}")
        console.print(f"[red]Search failed: {e}")
        return 0

    logger.info(f"[youtube] {'link' if link else 'query'}={query!r} -> {len(results)} video(s)")
    entries_manager.keep_order = link is not None
    for r in results:
        entries_manager.add(_video_entry(r))

    return len(entries_manager)


def process_search_result(select_title, selections=None, scrape_serie=None):
    """Route selected video to download_video."""
    if select_title is None:
        console.print("[yellow]No title selected.")
        return False

    return base_process_search_result(
        select_title=select_title,
        download_film_func=download_video,
        media_search_manager=entries_manager,
        table_show_manager=table_show_manager,
        selections=selections,
        scrape_serie=scrape_serie,
    )


_search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    process_result=process_search_result,
)


def search(string_to_search: str = None, get_onlyDatabase: bool = False, direct_item: dict = None, selections: dict = None, scrape_serie=None):
    """``--url``: a video goes straight to the download, a playlist or channel is listed like the results of a search."""
    url = (context_tracker.site_options or {}).get("url")
    link = _as_link(url) or ""
    if url and direct_item is None and not get_onlyDatabase:
        if _is_youtube(link) and _VIDEO_ID_RE.search(link):
            direct_item = _resolve_url_to_item(link)
            if not direct_item:
                return False
        else:
            string_to_search = url
    return _search(string_to_search, get_onlyDatabase, direct_item, selections, scrape_serie)
