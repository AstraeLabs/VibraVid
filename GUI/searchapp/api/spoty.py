import logging

from .base import Entries, Episode
from .generic import GenericStreamingAPI

logger = logging.getLogger(__name__)


class SpotyAPI(GenericStreamingAPI):
    """Spotify (SpotiFLAC): songs download directly, albums are a one-season tracklist."""

    site_name = "spoty"
    base_url = "https://open.spotify.com"
    entry_default_type = "song"
    log_label = "Spoty"

    def _resolve_url(self, search_fn, query: str) -> list[Entries] | None:
        resolver = getattr(search_fn.get_module(), "resolve_url", None)
        if not callable(resolver):
            return None
        try:
            item = resolver(query.strip())
        except Exception:
            logger.exception(f"URL resolution failed for '{query}' on site '{self.site_name}'")
            return None
        return [self._build_entry(item)] if item else None

    def _build_scraper(self, media_item: Entries):
        return self._get_search_fn().get_module()._build_album_scraper(media_item)

    def get_series_metadata(self, media_item: Entries):
        return super().get_series_metadata(media_item) if media_item.is_album else None

    def _map_episode(self, ep, idx: int) -> Episode:
        duration = ep.get("duration_seconds") or ep.get("duration")
        return Episode(
            number=ep.get("number") or idx,
            name=ep.get("name", ""),
            id=ep.get("id"),
            duration=round(duration / 60) if duration else None,
        )

    def start_download(self, media_item: Entries, season: str | None = None, episodes: str | None = None) -> bool:
        """Forward a selected song or album to Spotify's process_search_result."""
        from VibraVid.services.spoty import process_search_result

        return process_search_result(
            media_item,
            selections=self._make_selections(season, episodes),
            scrape_serie=self.get_cached_scraper(media_item),
        ) is not False
