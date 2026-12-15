# 14.12.26

import base64
import json
import logging
import re
import time
import unicodedata
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi.requests.exceptions import HTTPError
from rich.console import Console

from VibraVid.services._base.object import Episode, Season, SeasonManager
from VibraVid.utils.http_client import create_client, get_userAgent, get_with_retry

console = Console()
logger = logging.getLogger(__name__)

BASE_URL = "https://www.la7.it"
LA7PLAY_URL = "https://www.la7play.it"
PAGE_SIZE = 20

# API GraphQL
URL_GQL = "https://www.la7play.it/api/gql/"
URL_GQL_SEARCH = "https://www.la7play.it/api/gql-search/"
GQL_CONTENT_SLOTS = "eed01397c9d98bba"
GQL_SEARCH = "4da1e384f8a63808"
DOCUMENTARIES_PATH = "/documentari"


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    return "".join(char for char in value if not unicodedata.combining(char)).lower()


def _gql_vars(variables):
    js = json.dumps(variables, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "/" + base64.urlsafe_b64encode(js.encode("utf-8")).decode().rstrip("=")


def _gql_query(client, hash_, variables=None, base=URL_GQL):
    url = base + hash_ + (_gql_vars(variables) if variables else "")
    r = get_with_retry(
        client,
        url,
        retries=1,
        timeout=15,
        headers={"accept": "application/json"},
    )
    r.raise_for_status()
    payload = r.json()
    errors = payload.get("errors")
    data = payload.get("data")
    if errors:
        logger.warning("La7 GQL errors: %s", errors[:2])
        if not data:
            raise RuntimeError("La7 GraphQL query returned errors without data")
    return data or {}


def _catalog_matches(query: str, title: str, path: str) -> bool:
    import difflib

    terms = [t for t in re.findall(r"[a-z0-9]+", _normalize(query)) if len(t) >= 2]
    if not terms:
        return True
    content = _normalize(f"{title} {path}")
    content_words = re.findall(r"[a-z0-9]+", content)

    if all(term in content for term in terms):
        return True

    fuzzy_applied = False
    for term in terms:
        if len(term) < 4:
            continue
        fuzzy_applied = True
        term_matched = False
        for word in content_words:
            if len(word) < 4:
                continue
            ratio = difflib.SequenceMatcher(None, term, word).ratio()
            if ratio >= 0.85:
                term_matched = True
                break
        if not term_matched:
            return False
    if not fuzzy_applied:
        return False
    return True


def _search_page(client, query, page, content_type):
    """Return one page of search results (up to 20 hits) from the GQL API."""
    data = _gql_query(
        client,
        GQL_SEARCH,
        {
            "q": query,
            "page": page,
            "pageSize": PAGE_SIZE,
            "filters": {"contentTypes": [content_type]},
        },
        URL_GQL_SEARCH,
    )
    site_search = data.get("siteSearch") or {}
    hits = []
    for group in site_search.get("groups") or []:
        if group.get("contentType") == content_type:
            hits.extend(group.get("hits") or [])
    total_pages = site_search.get("totalPages", 1)
    return hits, total_pages


def get_programs(query: str) -> list[tuple[str, str]]:
    """Search the relevance-ranked program results."""
    results = []
    try:
        with create_client(
            headers={"user-agent": get_userAgent(), "accept": "application/json"}
        ) as client:
            hits, _ = _search_page(client, query, 1, "property")
            for hit in hits:
                title = (hit.get("title") or "").strip()
                path = hit.get("url") or ""
                if not title or not path:
                    continue
                if _catalog_matches(query, title, path):
                    results.append((title, urlparse(path).path))
    except HTTPError as exc:
        logger.warning("La7 get_programs failed: %s", exc)
    return results


def get_films(query: str) -> list[tuple[str, str]]:
    """Search the first relevance-ranked page of film results."""
    results = []
    seen = set()
    try:
        with create_client(
            headers={"user-agent": get_userAgent(), "accept": "application/json"}
        ) as client:
            hits, _ = _search_page(client, query, 1, "film")
            for hit in hits:
                url = hit.get("url")
                if not url or url in seen:
                    continue
                seen.add(url)
                if url.startswith("/documentari/"):
                    continue
                title = (hit.get("title") or "").strip()
                if _catalog_matches(query, title, url):
                    results.append((title, urljoin(LA7PLAY_URL, url)))
    except HTTPError as exc:
        logger.warning("La7 get_films failed: %s", exc)
    return results


def get_videos(query: str) -> list[tuple[str, str]]:
    """Search playable video results, including documentary singles and episodes."""
    results = []
    seen = set()
    try:
        with create_client(
            headers={"user-agent": get_userAgent(), "accept": "application/json"}
        ) as client:
            hits, _ = _search_page(client, query, 1, "video")
            for hit in hits:
                path = hit.get("url")
                title = (hit.get("title") or "").strip()
                if not path or not title or path in seen:
                    continue

                parent = (hit.get("propertyName") or "").strip()
                if parent and _normalize(parent) not in _normalize(title):
                    title = f"{title} - {parent}"
                if not _catalog_matches(query, title, path):
                    continue

                seen.add(path)
                results.append((title, urljoin(LA7PLAY_URL, path)))
    except HTTPError as exc:
        logger.warning("La7 get_videos failed: %s", exc)
    return results


def get_documentaries(query: str) -> list[tuple[str, str]]:
    """Search documentary content slots, including series episodes."""
    results = []
    seen_items = set()
    seen_series = set()
    try:
        with create_client(
            headers={"user-agent": get_userAgent(), "accept": "application/json"}
        ) as client:
            data = _gql_query(client, GQL_CONTENT_SLOTS, {"path": DOCUMENTARIES_PATH})
            slots = (
                (data.get("route") or {}).get("entity") or {}
            ).get("contentSlots") or []

            for slot in slots:
                items = ((slot.get("paginatedItems") or {}).get("items") or [])
                for it in items:
                    tn = it.get("__typename")
                    if tn == "NodeEventoSingolo":
                        title = (it.get("title") or "").strip()
                        path = it.get("path") or ""
                        if not path.startswith("/documentari/"):
                            continue
                        if path in seen_items:
                            continue
                        if not _catalog_matches(query, title, path):
                            continue
                        seen_items.add(path)
                        results.append((title, urljoin(LA7PLAY_URL, path)))
                    elif tn == "NodeReplica":
                        prop = it.get("property") or {}
                        series_title = (prop.get("titolo") or "").strip()
                        ep_path = it.get("path") or ""
                        if not ep_path:
                            continue
                        if not (
                            re.match(r"^/([^/]+)/(?:puntate|episodi)/", ep_path)
                            or re.match(r"^/[^/]+-\d+$", ep_path)
                        ):
                            continue
                        # Build the property slug without hyphens or a trailing numeric ID.
                        segment = ep_path.split("/")[1]
                        segment = re.sub(r"-\d+$", "", segment)
                        slug = segment.replace("-", "")
                        if slug in seen_series:
                            continue
                        if not _catalog_matches(query, series_title, ep_path):
                            continue
                        seen_series.add(slug)
                        results.append((series_title, urljoin(LA7PLAY_URL, "/" + slug)))
    except HTTPError as exc:
        logger.warning("La7 get_documentaries failed: %s", exc)
    return results


class GetSerieInfo:
    """Load a program's video categories and their episodes on demand."""

    def __init__(self, path_id: str):
        self.base_url = BASE_URL
        self.path_id = path_id.strip("/")
        self.series_name = None
        self.seasons_manager = SeasonManager()
        self._loaded_sections = set()

    @property
    def program_path(self) -> str:
        path = "/" + self.path_id.strip("/")
        if path.endswith("/video"):
            path = path[:- len("/video")]
        return path.rstrip("/")

    @property
    def _program_slug_compact(self) -> str:
        return self.program_path.strip("/").replace("-", "")

    @staticmethod
    def _strip_trailing_numeric(segment: str) -> str:
        return re.sub(r"-\d+$", "", segment)

    def _is_program_path(self, path: str) -> bool:
        """True if *path* belongs to this program (compact or hyphenated slug,
        optional trailing numeric ID, e.g. /lingegneriadelpassato or
        /lingegneria-del-passato-397489)."""
        parts = urlparse(path).path.strip("/").split("/")
        if not parts:
            return False
        segment = self._strip_trailing_numeric(parts[0])
        return segment.replace("-", "") == self._program_slug_compact

    def _path_segments(self, path: str) -> list[str]:
        return urlparse(path).path.strip("/").split("/")

    def _resolve_series_name(self, client) -> str:
        """Get the canonical series name from the search API."""
        data = _gql_query(
            client,
            GQL_SEARCH,
            {
                "q": self.program_slug if hasattr(self, "program_slug") else self.program_path.strip("/").replace("-", ""),
                "page": 1,
                "pageSize": 5,
                "filters": {"contentTypes": ["property"]},
            },
            URL_GQL_SEARCH,
        )
        site_search = data.get("siteSearch") or {}
        for group in site_search.get("groups") or []:
                for hit in group.get("hits") or []:
                    if hit.get("contentType") == "property" and hit.get("url"):
                        title = (hit.get("title") or "").strip()
                        if title:
                            return title
        return self.path_id.replace("-", " ").title()

    def _fetch_page(self, client, section_url: str, page_number: int) -> str:
        page_url = urljoin(self.base_url, section_url)
        if page_number > 1:
            page_url = f"{page_url}?page={page_number}"
        rate_limit_attempts = 0
        while True:
            try:
                response = get_with_retry(
                    client, page_url, retries=1, timeout=20
                )
                return response.text
            except HTTPError as exc:
                response = getattr(exc, "response", None)
                if (
                    rate_limit_attempts >= 4
                    or response is None
                    or response.status_code != 429
                ):
                    raise
                rate_limit_attempts += 1
                retry_after = response.headers.get("Retry-After", "1")
                try:
                    delay = min(max(float(retry_after), 0.0), 30.0)
                except ValueError:
                    delay = 1.0
                logger.warning(
                    "La7 page %s rate-limited; retrying after %.1f seconds",
                    page_number,
                    delay,
                )
                time.sleep(delay)

    def _extract_sections(self, html: str) -> list[tuple[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        sections = []
        seen_urls = set()

        for link in soup.find_all("a", href=True):
            section_url = urljoin(self.base_url, link["href"])
            section_path = urlparse(section_url).path.rstrip("/")
            if not self._is_program_path(section_path):
                continue

            segments = self._path_segments(section_path)
            relative_path = "/".join(segments[1:]) if len(segments) > 1 else ""
            is_section = (
                relative_path in {"puntate", "video", "clip", "clips"}
                or relative_path.startswith(("video/", "clip/", "clips/"))
            )
            if not is_section or section_url in seen_urls:
                continue

            name = " ".join(link.stripped_strings).strip()
            if not name:
                image = link.find("img", alt=True)
                name = image.get("alt", "").strip() if image else ""
            if not name:
                name = (
                    relative_path.rsplit("/", 1)[-1].replace("-", " ").title()
                    if relative_path
                    else ""
                )

            sections.append((name, section_url))
            seen_urls.add(section_url)

        # When dedicated /video/<route> sections exist, drop the bare
        # /video section so duplicate entry points are not offered.
        specific_video_sections = [
            section
            for section in sections
            if len(self._path_segments(section[1])) >= 2
            and self._path_segments(section[1])[1] == "video"
        ]
        if specific_video_sections:
            sections = [
                section
                for section in sections
                if not (
                    len(self._path_segments(section[1])) == 2
                    and self._path_segments(section[1])[1] == "video"
                )
            ]
        return sections

    def _extract_episodes(
        self, html: str, section_url: str
    ) -> list[tuple[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        episodes = []
        seen_urls = set()

        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string or script.get_text())
            except (json.JSONDecodeError, TypeError):
                continue

            nodes = data.get("@graph", []) if isinstance(data, dict) else data
            if not isinstance(nodes, list):
                nodes = [nodes]
            for node in nodes:
                if not isinstance(node, dict) or node.get("@type") != "ItemList":
                    continue
                for entry in node.get("itemListElement", []):
                    item = entry.get("item", {}) if isinstance(entry, dict) else {}
                    if not isinstance(item, dict):
                        continue
                    item_url = item.get("url") or item.get("@id", "").split("#", 1)[0]
                    if not item_url:
                        continue
                    full_url = urljoin(self.base_url, item_url)
                    item_path = urlparse(full_url).path.rstrip("/")
                    if not self._is_program_path(item_path):
                        continue
                    title = item.get("name")
                    if not isinstance(title, str) or not title.strip():
                        continue
                    if full_url in seen_urls:
                        continue
                    seen_urls.add(full_url)
                    episodes.append((title.strip(), full_url))

        if episodes:
            return episodes

        # Fallback: extract from <img alt> links on the page
        section_path = urlparse(section_url).path.rstrip("/")
        is_episodes_section = (
            self._path_segments(section_path)[1] == "puntate"
            if len(self._path_segments(section_path)) >= 2
            else False
        )
        for link in soup.find_all("a", href=True):
            image = link.find("img", alt=True)
            if not image:
                continue
            episode_url = urljoin(self.base_url, link["href"])
            episode_path = urlparse(episode_url).path.rstrip("/")
            if not self._is_program_path(episode_path):
                continue
            if episode_path == section_path:
                continue
            # When viewing the puntate section, only accept episodes whose
            # path route is one of the expected forms, or that are standalone
            # single-segment program-ID URLs (e.g. /lingegneria-del-passato-397489).
            if is_episodes_section:
                ep_segments = self._path_segments(episode_path)
                route = ep_segments[1] if len(ep_segments) >= 2 else None
                if route not in ("puntate", "episodi", "rivedila7") and len(ep_segments) != 1:
                    continue
            title = image.get("alt", "").strip() or " ".join(link.stripped_strings)
            if title:
                episodes.append((title, episode_url))
                seen_urls.add(episode_path)
        return episodes

    def _has_next_page(self, html: str, section_url: str, page_number: int) -> bool:
        section_key = urlparse(section_url).path.rstrip("/")
        expected_page = str(page_number + 1)
        soup = BeautifulSoup(html, "html.parser")
        for link in soup.find_all("a", href=True):
            page_url = urlparse(urljoin(self.base_url, link["href"]))
            page_key = page_url.path.rstrip("/")
            if (
                page_key == section_key
                and parse_qs(page_url.query).get("page") == [expected_page]
            ):
                return True
        return False

    def collect_info_title(self) -> None:
        """Load the category labels without fetching their episode lists."""
        try:
            with create_client(headers={"user-agent": get_userAgent()}) as client:
                response = client.get(
                    urljoin(self.base_url, self.program_path), timeout=20
                )
                response.raise_for_status()
                html = response.text

            soup = BeautifulSoup(html, "html.parser")
            heading = soup.find("h1")
            if heading:
                name = " ".join(heading.stripped_strings)
                # la7.it sometimes wraps the H1 in literal quote characters.
                self.series_name = name.strip('"').strip("'")
            else:
                self.series_name = self.path_id.replace("-", " ").title()
            sections = self._extract_sections(html)
            if not sections:
                sections = [("Puntate", self.program_path + "/puntate")]

            for category_number, (name, section_url) in enumerate(sections, 1):
                self.seasons_manager.add(
                    Season(
                        number=category_number,
                        name=name,
                        type="Category",
                        slug=section_url,
                    )
                )
        except HTTPError as exc:
            logger.warning("La7 categories could not load for %s: %s", self.program_path, exc)
            console.print(f"[red]Could not load La7 categories: {exc}")

        # la7.it intermittently serves a page without the H1 heading: fall
        # back to the canonical title from the search API.
        if not self.series_name or self.series_name.replace("-", "").lower() == self.path_id.replace("-", "").replace("/", "").lower():
            try:
                with create_client(
                    headers={
                        "user-agent": get_userAgent(),
                        "accept": "application/json",
                    }
                ) as client:
                    self.series_name = self._resolve_series_name(client)
            except Exception as exc:
                logger.warning("La7 series name resolution failed: %s", exc)

    def getEpisodeSeasons(self, season_number: int) -> list:
        """Fetch the selected category's episode pages on demand."""
        season = self.seasons_manager.get_season_by_number(season_number)
        if not season:
            console.print(f"[red]La7 category {season_number} not found")
            return []
        if season_number not in self._loaded_sections:
            seen_urls = {episode.url for episode in season.episodes.episodes}
            page_number = 1
            try:
                with create_client(headers={"user-agent": get_userAgent()}) as client:
                    while True:
                        html = self._fetch_page(client, season.slug, page_number)
                        for title, episode_url in self._extract_episodes(
                            html, season.slug
                        ):
                            if episode_url in seen_urls:
                                continue
                            seen_urls.add(episode_url)
                            episode_number = len(season.episodes) + 1
                            season.episodes.add(
                                Episode(
                                    id=str(episode_number),
                                    number=episode_number,
                                    name=title,
                                    url=episode_url,
                                )
                            )
                        if not self._has_next_page(html, season.slug, page_number):
                            break
                        page_number += 1
                self._loaded_sections.add(season_number)
            except HTTPError as exc:
                logger.warning(
                    "La7 category %s failed at page %s: %s",
                    season.name,
                    page_number,
                    exc,
                )
                console.print(
                    f"[red]Could not load La7 category '{season.name}' "
                    f"at page {page_number}: {exc}"
                )
        return season.episodes.episodes
