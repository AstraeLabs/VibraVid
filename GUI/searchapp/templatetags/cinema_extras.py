# 28.07.26

from django import template

from VibraVid.services._base.site_loader import service_meta

register = template.Library()
__all__ = ["provider"]


@register.filter
def provider(alias: str) -> str:
    """Return a human-readable provider name for a given alias."""
    key = str(alias or "").strip()
    if not key:
        return ""

    known = service_meta(key).get("label")
    if known:
        return known

    words = key.replace("_", " ").replace("-", " ").split()
    return " ".join(w[:1].upper() + w[1:] if w.islower() else w for w in words)
