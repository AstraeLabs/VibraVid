# 17.12.26

import logging

from .base import Entries, Episode, Season
from .generic import GenericStreamingAPI

logger = logging.getLogger(__name__)


class DeezerAPI(GenericStreamingAPI):
    """Deezer: songs download directly, albums and playlists are a tracklist (one season per disc)."""
    site_name = "deezer"
    base_url = "https://www.deezer.com"
    entry_default_type = "song"
    log_label = "Deezer"

    def _build_scraper(self, media_item: Entries):
        module = self._get_search_fn().get_module()
        return module._build_collection_scraper(media_item)

    def get_series_metadata(self, media_item: Entries) -> list[Season] | None:
        """Tracklist of an album/playlist/podcast as seasons; songs have none."""
        if str(getattr(media_item, "type", "")).lower() not in ("album", "playlist", "podcast"):
            return None

        scraper = self.get_cached_scraper(media_item)
        if scraper is None:
            scraper = self._build_scraper(media_item)
            if scraper is None:
                logger.warning(f"Deezer album metadata skipped: no tracklist for '{media_item.name}'")
                return None
            self.set_cached_scraper(media_item, scraper)

        seasons: list[Season] = []
        for season_obj in scraper.seasons_manager.seasons:
            tracks = scraper.getEpisodeSeasons(season_obj.number)
            seasons.append(
                Season(
                    number=season_obj.number,
                    name=season_obj.name,
                    episodes=[
                        Episode(
                            number=track.get("number") or (i + 1),
                            name=track.get("name", ""),
                            id=track.get("id"),
                            duration=(
                                round(track["duration_seconds"] / 60)
                                if track.get("duration_seconds")
                                else (round(track["duration"] / 60) if isinstance(track.get("duration"), (int, float)) and track["duration"] else None)
                            ),
                        )
                        for i, track in enumerate(tracks)
                    ],
                )
            )
        return seasons or None
