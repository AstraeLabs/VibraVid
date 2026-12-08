# 06.12.26

from VibraVid.services._base.site_loader import resolve_service_submodule

from .base import Entries
from .generic import GenericStreamingAPI

GetSerieInfo = resolve_service_submodule("justwatch", "scrapper").GetSerieInfo
_UNKNOWN_YEAR = "9999"


class JustWatchAPI(GenericStreamingAPI):
    site_name = "justwatch"
    base_url = "https://www.justwatch.com"
    log_label = "JustWatch"
    entry_default_type = "movie"

    def _build_entry(self, item_dict: dict) -> Entries:
        entry = super()._build_entry(item_dict)
        if str(entry.year) == _UNKNOWN_YEAR:
            entry.year = None
        return entry

    def _build_scraper(self, media_item: Entries):
        """The show in the catalog (country / language) the search found it in."""
        raw = media_item.raw_data or {}
        catalog = {key: raw[name] for key, name in (("country", "country"), ("language", "provider_language")) if raw.get(name)}
        if not media_item.url:
            print(f"[JustWatch] Error: Missing URL for {media_item.name}")
            return None
        return GetSerieInfo(media_item.url, media_item.name, **catalog)
