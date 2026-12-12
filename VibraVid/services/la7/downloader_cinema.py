# 11.10.26
# LA7 Cinema downloader - Widevine DRM (Kodi plugin approach)

import os

from rich.console import Console

from VibraVid.core.downloader import DASH_Downloader
from VibraVid.core.drm.system import DRMType
from VibraVid.services._base import Entries, movie_folder
from VibraVid.services._base.tv_display_manager import map_movie_path
from VibraVid.utils import config_manager, os_manager, start_message
from VibraVid.utils.http_client import get_userAgent

from .client import get_playback_info
from .downloader import _build_widevine_license_info

console = Console()
extension_output = config_manager.config.get("PROCESS", "extension")

def download_film_cinema(select_title: Entries):
    start_message()
    info = get_playback_info(select_title.url)
    
    if not info["dash_url"]:
        raise ValueError("La7 Cinema page does not expose a DASH source")
    
    if not info["drm"]:
        raise ValueError("La7 Cinema content is expected to be DRM protected")
    
    path_components, filename = map_movie_path(info["title"], getattr(select_title, "year", None))
    output_dir = os_manager.get_sanitize_path(movie_folder(*path_components))
    output_path = os.path.join(output_dir, f"{filename}.{extension_output}")
    
    # Build Widevine license URL and headers (Kodi plugin approach)
    license_url, license_headers = _build_widevine_license_info(select_title.url)
    console.print(f"[cyan]Widevine license URL: {license_url}")
    
    console.print("[cyan]Attempting download with Widevine...")
    result = DASH_Downloader(
        mpd_url=info["dash_url"],
        mpd_headers={"referer": select_title.url, "user-agent": get_userAgent()},
        license_url=license_url,
        license_headers=license_headers,
        output_path=output_path,
        drm_preference=DRMType.WIDEVINE,
    ).start()
    
    if result and not result.error:
        return result
    
    console.print(f"[yellow]Widevine failed: {result.error if result else 'Unknown error'}")
    return None