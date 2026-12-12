# 10.12.26

from VibraVid.services.plex.client import is_rating_key
from VibraVid.services.plex.scrapper import GetSerieInfo

from .base import Entries
from .generic import GenericStreamingAPI


class Plex(GenericStreamingAPI):
    site_name = "plex"
    base_url = "https://watch.plex.tv"
    log_label = "Plex"

    def _build_scraper(self, media_item: Entries):
        return GetSerieInfo(
            url=media_item.url,
            slug=media_item.slug,
            rating_key=str(media_item.id) if is_rating_key(media_item.id) else None,
            series_name=media_item.name,
            year=media_item.year,
        )