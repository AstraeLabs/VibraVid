# 10.12.26

from VibraVid.services._base.site_loader import resolve_service_submodule

from .base import Entries
from .generic import GenericStreamingAPI

GetSerieInfo = resolve_service_submodule("plex", "scrapper").GetSerieInfo
is_rating_key = resolve_service_submodule("plex", "client").is_rating_key


class Plex(GenericStreamingAPI):
    site_name = "plex"
    base_url = "https://watch.plex.tv"
    log_label = "Plex"

    def _build_entry(self, item_dict):
        fields = {
            "id": item_dict.get("id"),
            "name": item_dict.get("name"),
            "slug": item_dict.get("slug", ""),
            "path_id": item_dict.get("path_id"),
            "type": item_dict.get("type", self.entry_default_type),
            "url": item_dict.get("url"),
            "poster": item_dict.get("image"),
            "year": item_dict.get("year"),
            "tmdb_id": item_dict.get("tmdb_id"),
            "provider_language": item_dict.get("provider_language"),
            "desc": item_dict.get("desc"),
        }
        return Entries(**fields, raw_data=item_dict)

    def _build_scraper(self, media_item: Entries):
        id_ = getattr(media_item, "id", None)
        rating_key = str(id_) if id_ else None
        return GetSerieInfo(
            url=getattr(media_item, "url", None),
            slug=getattr(media_item, "slug", None),
            rating_key=rating_key if is_rating_key(rating_key) else None,
            series_name=getattr(media_item, "name", None),
            year=getattr(media_item, "year", None),
        )