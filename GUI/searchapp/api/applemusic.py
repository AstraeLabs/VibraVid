# 27.12.26

import logging

from .base import Entries, Episode, Season
from .generic import GenericStreamingAPI

logger = logging.getLogger(__name__)


class AppleMusicAPI(GenericStreamingAPI):
    """Apple Music: songs download directly, albums and playlists are a tracklist (one season per disc)."""

    site_name = "applemusic"
    base_url = "https://music.apple.com"
    entry_default_type = "song"
    log_label = "Apple Music"

    def _build_scraper(self, media_item: Entries):
        module = self._get_search_fn().get_module()
        is_playlist = str(getattr(media_item, "type", "")).lower() == "playlist"
        return module._build_collection_scraper(media_item, is_playlist=is_playlist)

    def get_series_metadata(self, media_item: Entries) -> list[Season] | None:
        """Tracklist of an album or playlist as seasons; songs have none."""
        if str(getattr(media_item, "type", "")).lower() not in ("album", "playlist"):
            return None

        scraper = self.get_cached_scraper(media_item)
        if scraper is None:
            scraper = self._build_scraper(media_item)
            if scraper is None:
                logger.warning(f"Apple Music metadata skipped: no tracklist for '{media_item.name}'")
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
                                else None
                            ),
                        )
                        for i, track in enumerate(tracks)
                    ],
                )
            )
        return seasons or None
