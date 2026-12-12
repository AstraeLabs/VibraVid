# 23.07.26

import logging
import os
from urllib.parse import urlparse

from VibraVid.utils import config_manager
from VibraVid.utils.disk_cache import path_lock
from VibraVid.utils.http_client import fetch_image_bytes

logger = logging.getLogger(__name__)

def _tmdb_cache_path(url: str) -> str | None:
    """Resolve `.cache/images/tmdb/<image_path_basename>` for a TMDB image URL"""
    try:
        name = os.path.basename(urlparse(url).path)
    except Exception:
        return None
    if not name:
        return None
    return os.path.join(config_manager.base_path, ".cache", "images", "tmdb", name)


def get_cached_tmdb_image(url: str | None) -> bytes | None:
    """Return TMDB image bytes for *url*, from disk cache if present, else fetch + persist."""
    if not url:
        return None

    path = _tmdb_cache_path(url)
    if not path:
        return fetch_image_bytes(url)

    with path_lock(path):
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"[image_cache] could not read {path}: {e}")

        data = fetch_image_bytes(url)
        if data:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(data)
            except Exception as e:
                logger.warning(f"[image_cache] could not persist {path}: {e}")
        return data
