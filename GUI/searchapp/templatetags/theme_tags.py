"""Tag template del gestore temi: foglio di stile attivo + pannello Settings."""

from django import template
from django.urls import reverse
from django.utils.html import format_html

from .. import security, themes

register = template.Library()


@register.simple_tag
def theme_stylesheet() -> str:
    """<link> al CSS del tema attivo (vuoto per Classic).

    Il foglio viene servito dalla cartella del tema, non da /theme.css, così gli
    url() relativi scritti dall'autore (``url("assets/foto.png")``) risolvono
    dentro il tema senza percorsi assoluti.
    """
    current = themes.active()
    if current["id"] == themes.BUILTIN_ID:
        return ""
    _, token = themes.stylesheet()
    href = reverse("theme_asset", kwargs={"theme_id": current["id"], "path": current["css"]})
    return format_html('<link rel="stylesheet" href="{}?v={}" />', href, token)


@register.inclusion_tag("searchapp/_themes_panel.html", takes_context=True)
def theme_panel(context) -> dict:
    classic = {
        "id": themes.BUILTIN_ID,
        "name": themes.BUILTIN_NAME,
        "version": "",
        "author": "",
        "description": "La GUI di serie, senza override. Sempre disponibile.",
        "preview": "",
        "has_preview": False,
    }
    return {
        "themes": [classic] + themes.installed(),
        "current": themes.active_id(),
        "upload_allowed": security.theme_upload_allowed(),
    }
