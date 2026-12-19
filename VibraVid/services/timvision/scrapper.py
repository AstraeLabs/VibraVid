# 13.10.26
# By @Syncs-Luca98

import logging

from VibraVid.services._base.object import Episode, Season, SeasonManager

from .client import TIMVISION_HODOR_API, TimvisionClient

logger = logging.getLogger(__name__)

_client: TimvisionClient | None = None


def _get_client() -> TimvisionClient:
    global _client
    if _client is None:
        _client = TimvisionClient()
    return _client


def _is_included_in_subscription(availability: str, item: dict = None) -> bool:
    """Check if content is included in standard TIMvision subscription."""
    # Use original item flags for reliable TVOD/SVOD detection
    is_tvod = item.get("isTVoD", False) if item else False
    alt_logo = (item.get("altLogoChannel") or "").upper() if item else ""
    avail_upper = availability.upper()
    
    # Reliable status from the Hapi playset (when available)
    if avail_upper.startswith("INCLUDED"):
        return True
    if any(avail_upper.startswith(prefix) for prefix in ("PURCHASE/RENTAL", "EXTERNAL", "TRAILER", "UNAVAILABLE")):
        return False

    # Explicitly excluded: TVOD/pay-per-view and external deeplink players
    if is_tvod:
        return False
    if "TVOD" in alt_logo:
        return False
    if any(keyword in alt_logo for keyword in ("PRIME", "DISNEY", "HBO", "NETFLIX", "APPLE")):
        return False
    if any(keyword in avail_upper for keyword in ("PRIME", "PURCHASE/RENTAL")):
        return False

    # Explicitly included providers (use TIMvision player)
    included_keywords = (
        "TIMVISION",
        "PARAMOUNT",      # Paramount+ via TIMvision player
        "MEDIASET",       # Mediaset catch up / SVOD
        "DISCOVERY",      # Discovery+ via TIMvision
        "KIDS",           # TIMvision kids
        "LA7",            # la7svod
    )
    if any(keyword in alt_logo for keyword in included_keywords):
        return True
    if any(keyword in avail_upper for keyword in included_keywords):
        return True

    # TIMvision SVOD (but not TVOD) - check both old and new label formats
    if "SVOD (TIMVISION)" in avail_upper or "INCLUDED (TIMVISION)" in avail_upper:
        return True

    # Series are typically included (fallback for items without partner info)
    if availability == "Serie":
        return True

    # Missing offer metadata (the search API often omits it): keep the item,
    # the playback check on the playset decides whether the account can play it
    return not alt_logo and availability == "Unknown"


def search_timvision(query: str, only_included: bool = True) -> list[dict]:
    """Search TIMvision and return list of content items.
    
    Args:
        query: Search query string
        only_included: If True, filter to only content included in TIMvision subscription
                      (SVOD from TIMvision, Mediaset, Discovery). Default True.
    """
    try:
        client = _get_client()
        results = client.search(query)
        processed = []
        for item in results:
            # Handle different possible field names from hodor API
            item_id = item.get("contentID", item.get("id", item.get("contentId", item.get("pid", ""))))
            title = item.get("title", item.get("name", item.get("displayName", "")))
            item_type = item.get("type", item.get("contentType", "")).lower()
            year = str(item.get("year", item.get("releaseYear", item.get("productionYear", "9999"))))
            image = item.get("URLImage", item.get("image", item.get("poster", item.get("thumbnail", item.get("cover", "")))))
            
            # Skip purely numeric IDs (likely people/actors, not playable content)
            if item_id and item_id.isdigit():
                logger.debug(f"Skipping person/actor: {item_id} - {title}")
                continue
            
            # Skip personality type
            if item_type == "personality":
                logger.debug(f"Skipping personality: {item_id} - {title}")
                continue
            
            # Determine type: movie vs series
            if item_type in ("movie", "film", "vod", "unit", "vod"):
                content_type = "movie"
            elif item_type in ("series", "tv", "show", "season", "episode", "folder"):
                content_type = "tv"
            else:
                # Default to movie if unsure
                content_type = "movie"
            
            # Quick static check first: avoid a playset request for clearly external/TVOD items
            if only_included:
                quick_availability = client.get_availability_label(item, use_playset=False)
                if not _is_included_in_subscription(quick_availability, item):
                    logger.debug(f"Skipping excluded content: {item_id} - {title} ({quick_availability})")
                    continue

            # Reliable availability from the Hapi playset (falls back to search metadata)
            availability = client.get_availability_label(item)

            # Filter by subscription inclusion (pass full item for partner check on series)
            if only_included and not _is_included_in_subscription(availability, item):
                logger.debug(f"Skipping excluded content: {item_id} - {title} ({availability})")
                continue
            
            processed.append({
                "id": item_id,
                "name": title,
                "type": content_type,
                "year": year,
                "image": image,
                "duration": item.get("duration", item.get("runtime", "")),
                "availability": availability,
            })
        return processed
    except Exception as e:
        logger.error(f"TIMvision search error: {e}")
        return []


def get_content_metadata(content_id: str) -> dict | None:
    """Get full metadata for a content item."""
    try:
        client = _get_client()
        return client.get_content(content_id)
    except Exception as e:
        logger.error(f"TIMvision metadata error: {e}")
        return None


class GetSerieInfo:
    """Season/episode tree for a TIMvision series brand ID."""

    def __init__(self, brand_id: str, series_name: str | None = None, year=None):
        self.brand_id = brand_id
        self.series_name = series_name or brand_id
        self.year = year
        self.seasons_manager = SeasonManager()
        self._loaded = False

    def _fetch_season_ids(self) -> list[tuple[int, str]]:
        """Fetch brand detail from hodor API and extract all season IDs with their numbers.
        
        Returns:
            List of (season_number, season_id) tuples
        """
        client = _get_client()
        if not client.token:
            client._authenticate()
        if not client.token:
            return []
        
        try:
            url = f"{TIMVISION_HODOR_API}/detail/{client.token}/okapi/{self.brand_id}.json"
            params = {"detailType": "detailShow", "objectType": "brand"}
            headers = {"xx-operator": "pc", "xx-service": "mycanal", "xx-available-display-languages": "it-IT"}
            resp = client._session.get(url, params=params, headers=headers, timeout=30)
            if resp.status_code != 200:
                logger.warning(f"TIMvision brand detail failed: {resp.status_code}")
                return []
            
            data = resp.json()
            seasons = data.get("detail", {}).get("seasons", [])
            result = []
            for s in seasons:
                season_number = s.get("seasonNumber")
                season_id = s.get("contentID")
                if season_number and season_id:
                    result.append((season_number, season_id))
            
            if result:
                logger.debug(f"TIMvision: found {len(result)} seasons for brand {self.brand_id}: {result}")
            return result
        except Exception as e:
            logger.warning(f"TIMvision: failed to fetch brand detail for season IDs: {e}")
            return []

    def _load_episodes(self) -> None:
        if self._loaded:
            return
        
        client = _get_client()
        seasons = self._fetch_season_ids()
        
        by_number: dict[int, Season] = {}
        
        if seasons:
            # Fetch episodes for each season
            for season_number, season_id in seasons:
                episodes = client.get_episodes(self.brand_id, season_id=season_id)
                for ep in episodes:
                    ep_season_number = ep.get("season") or season_number
                    episode_number = ep.get("episode") or 0
                    season = by_number.get(ep_season_number)
                    if season is None:
                        season = by_number[ep_season_number] = self.seasons_manager.add(
                            Season(
                                id=self.brand_id,
                                number=ep_season_number,
                                name=f"Stagione {ep_season_number}",
                                slug=self.brand_id,
                            )
                        )
                    season.episodes.add(
                        Episode(
                            id=ep["id"],
                            number=episode_number,
                            name=ep.get("name") or f"Episodio {episode_number}",
                            image=ep.get("image", ""),
                            year=self.year,
                        )
                    )
        else:
            # Fallback: fetch episodes without season ID (returns season 1 only)
            episodes = client.get_episodes(self.brand_id)
            for ep in episodes:
                season_number = ep.get("season") or 1
                episode_number = ep.get("episode") or 0
                season = by_number.get(season_number)
                if season is None:
                    season = by_number[season_number] = self.seasons_manager.add(
                        Season(
                            id=self.brand_id,
                            number=season_number,
                            name=f"Stagione {season_number}",
                            slug=self.brand_id,
                        )
                    )
                season.episodes.add(
                    Episode(
                        id=ep["id"],
                        number=episode_number,
                        name=ep.get("name") or f"Episodio {episode_number}",
                        image=ep.get("image", ""),
                        year=self.year,
                    )
                )
        self._loaded = True

    def getNumberSeason(self) -> int:
        self._load_episodes()
        return len(self.seasons_manager.seasons)

    def getEpisodeSeasons(self, season_number: int) -> list:
        self._load_episodes()
        season = self.seasons_manager.get_season_by_number(season_number)
        if not season:
            logger.error(f"TIMvision: season {season_number} not found")
            return []
        return season.episodes.episodes