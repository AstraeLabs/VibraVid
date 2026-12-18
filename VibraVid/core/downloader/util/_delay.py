# 15.12.26

from VibraVid.utils import config_manager


def download_delay() -> int:
    """Seconds to wait after a movie/episode (``DOWNLOAD.delay_after_download`` or ``--delay``).

    Read when the wait starts, never at import: with ``-i SITE`` the downloaders are imported before the command-line options are applied.
    """
    return max(0, config_manager.config.get_int("DOWNLOAD", "delay_after_download"))
