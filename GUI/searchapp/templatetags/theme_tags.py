# 29.11.26

import logging

from django import template
from django.urls import reverse
from django.utils.html import format_html

from .. import security, themes

logger = logging.getLogger(__name__)
register = template.Library()


@register.simple_tag
def theme_stylesheet() -> str:
    """The <link> to the active theme's stylesheet, empty for Classic.

    The stylesheet is served from the theme's own folder, so the relative url()s its author wrote
    (``url("assets/bg.png")``) resolve inside the theme. A theme folder that can't be read never breaks the page.
    """
    try:
        sheet = themes.active_stylesheet()
    except Exception:
        logger.exception("Active theme unreadable, using Classic")
        return ""
    if sheet is None:
        return ""
    theme_id, css, version = sheet
    href = reverse("theme_asset", kwargs={"theme_id": theme_id, "path": css})
    return format_html('<link rel="stylesheet" href="{}?v={}" />', href, version)


@register.inclusion_tag("searchapp/_themes_panel.html")
def theme_panel() -> dict:
    try:
        installed, current = themes.installed(), themes.active_id()
    except Exception:
        logger.exception("Theme list unreadable")
        installed, current = [], themes.BUILTIN_ID
    return {
        "themes": [themes.classic(), *installed],
        "current": current,
        "classic_id": themes.BUILTIN_ID,
        "upload_allowed": security.theme_upload_allowed(),
    }
