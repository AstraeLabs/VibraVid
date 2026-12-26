# 26.12.26

from VibraVid.utils import config_manager


def display_selected_only_enabled(requested: bool) -> bool:
    """True only when the service requested selected-only display AND auto_select is enabled."""
    if not requested:
        return False
    try:
        return bool(config_manager.config.get_bool("DOWNLOAD", "auto_select"))
    except Exception:
        return True
