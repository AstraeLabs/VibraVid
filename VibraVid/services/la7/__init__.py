# 13.12.26

import concurrent.futures
import re
from urllib.parse import urljoin, urlparse

from curl_cffi.requests.exceptions import HTTPError
from rich.console import Console

from VibraVid.services._base import Entries, EntriesManager
from VibraVid.services._base.site_search_manager import make_search_entrypoints
from VibraVid.utils import TVShowManager

from .downloader import download_film, download_series
from .scrapper import (
    BASE_URL,
    _normalize,
    get_documentaries,
    get_films,
    get_programs,
    get_videos,
)

indice = 10
_useFor = "Film_Serie"
console = Console()
entries_manager = EntriesManager()
table_show_manager = TVShowManager()


def _search_programs(query_key: str) -> list[Entries]:
    """Search La7Play's public program listing."""
    try:
        return [
            Entries(
                name=title,
                type="tv",
                url=urljoin(BASE_URL, pathname.rstrip("/") + "/video"),
                year="9999",
                path_id=pathname,
            )
            for title, pathname in get_programs(query_key)
        ]
    except HTTPError:
        return []
    except Exception as exc:
        console.print(f"[red]La7 programs search error: {exc}")
        return []


def _search_films(query_key: str) -> list[Entries]:
    try:
        return [
            Entries(name=title, type="movie", url=url, year="9999")
            for title, url in get_films(query_key)
        ]
    except HTTPError:
        return []
    except Exception as exc:
        console.print(f"[red]La7 cinema search error: {exc}")
        return []


def _search_documentaries(query_key: str) -> list[Entries]:
    try:
        entries = []
        for title, url in get_documentaries(query_key):
            pathname = urlparse(url).path.rstrip("/")
            # Standalone documentaries under /documentari/ are movies, not series.
            if pathname.startswith("/documentari/"):
                entries.append(
                    Entries(
                        name=title,
                        type="movie",
                        url=urljoin(BASE_URL, pathname),
                        year="9999",
                    )
                )
            else:
                entries.append(
                    Entries(
                        name=title,
                        type="tv",
                        url=urljoin(BASE_URL, pathname + "/video"),
                        year="9999",
                        path_id=pathname,
                    )
                )
        return entries
    except HTTPError:
        return []
    except Exception as exc:
        console.print(f"[red]La7 documentaries search error: {exc}")
        return []


def _search_videos(query_key: str) -> list[Entries]:
    try:
        return [
            Entries(name=title, type="movie", url=url, year="")
            for title, url in get_videos(query_key)
        ]
    except HTTPError:
        return []
    except Exception as exc:
        console.print(f"[red]La7 video search error: {exc}")
        return []


def _is_program_episode(video: Entries, programs: list[Entries]) -> bool:
    video_words = re.findall(r"[a-z0-9]+", _normalize(video.name or ""))
    video_path = urlparse(video.url or "").path.rstrip("/")

    for program in programs:
        program_words = re.findall(r"[a-z0-9]+", _normalize(program.name or ""))
        program_path = (getattr(program, "path_id", "") or "").rstrip("/")
        name_matches = any(
            video_words[index:index + len(program_words)] == program_words
            for index in range(len(video_words) - len(program_words) + 1)
        ) if program_words else False
        if (
            name_matches
            or (
                program_path
                and video_path.startswith(program_path + "/")
            )
        ):
            return True
    return False


def _is_exact_program_query(query: str, programs: list[Entries]) -> bool:
    query_words = re.findall(r"[a-z0-9]+", _normalize(query))
    return any(
        query_words == re.findall(r"[a-z0-9]+", _normalize(program.name or ""))
        for program in programs
    )


def title_search(query: str, section: str | None = None) -> int:
    entries_manager.clear()
    table_show_manager.clear()
    query_key = _normalize(query)

    if section == "programs":
        # Search only programs catalog (/programmi)
        try:
            candidates = _search_programs(query_key)
        except Exception as exc:
            console.print(f"[yellow]La7 programs search error: {exc}")
            candidates = []
    elif section == "films":
        # Search only films catalog (/film)
        try:
            candidates = _search_films(query_key)
        except Exception as exc:
            console.print(f"[yellow]La7 films search error: {exc}")
            candidates = []
    elif section == "documentaries":
        # Search only documentaries catalog (/documentari)
        try:
            candidates = _search_documentaries(query_key)
        except Exception as exc:
            console.print(f"[yellow]La7 documentaries search error: {exc}")
            candidates = []
    else:
        # Search all public catalogs in parallel (default behavior).
        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                executor.submit(_search_programs, query_key): "programs",
                executor.submit(_search_films, query_key): "films",
                executor.submit(_search_videos, query_key): "videos",
            }
            for future in concurrent.futures.as_completed(futures):
                results[futures[future]] = future.result()

        programs = results.get("programs", [])
        if _is_exact_program_query(query, programs):
            videos = []
        else:
            videos = [
                video
                for video in results.get("videos", [])
                if not _is_program_episode(video, programs)
            ]
        candidates = programs + results.get("films", []) + videos

    for entry in candidates:
        entries_manager.add(entry)

    return len(entries_manager)


search, process_search_result = make_search_entrypoints(
    title_search=title_search,
    entries_manager=entries_manager,
    table_show_manager=table_show_manager,
    download_film=download_film,
    download_series=download_series,
)