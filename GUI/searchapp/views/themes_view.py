"""Viste del gestore temi. JSON per le azioni, CSS/asset per il browser."""

from __future__ import annotations

import logging

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods

from .. import security, themes
from ..themes import ThemeError

logger = logging.getLogger(__name__)


def _error(exc: Exception, status: int = 400) -> JsonResponse:
    return JsonResponse({"success": False, "error": str(exc)}, status=status)


def _guarded() -> bool:
    return security.theme_upload_allowed()


@require_http_methods(["GET"])
def theme_css(request: HttpRequest) -> HttpResponse:
    """Foglio di stile del tema attivo; Classic risponde vuoto."""
    css, token = themes.stylesheet()
    response = HttpResponse(css, content_type="text/css; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    response["ETag"] = f'W/"{token}"'
    return response


@require_http_methods(["GET"])
def theme_asset(request: HttpRequest, theme_id: str, path: str) -> HttpResponse:
    try:
        target, content_type = themes.asset(theme_id, path)
    except ThemeError as exc:
        return _error(exc, status=404)
    response = HttpResponse(target.read_bytes(), content_type=content_type)
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_http_methods(["GET"])
def theme_list(request: HttpRequest) -> JsonResponse:
    current = themes.active_id()
    return JsonResponse({
        "success": True,
        "active": current,
        "upload_allowed": _guarded(),
        "themes": themes.installed(),
    })


@require_http_methods(["POST"])
def theme_activate(request: HttpRequest) -> JsonResponse:
    try:
        themes.set_active(request.POST.get("id", ""))
    except ThemeError as exc:
        return _error(exc)
    return JsonResponse({"success": True, "active": themes.active_id()})


@require_http_methods(["POST"])
def theme_delete(request: HttpRequest) -> JsonResponse:
    if not _guarded():
        return _error(ThemeError("upload temi disattivato (VIBRAVID_ALLOW_THEME_UPLOAD)"), status=403)
    try:
        themes.delete(request.POST.get("id", ""))
    except ThemeError as exc:
        return _error(exc)
    return JsonResponse({"success": True})


@require_http_methods(["POST"])
def theme_upload(request: HttpRequest) -> JsonResponse:
    if not _guarded():
        return _error(ThemeError("upload temi disattivato (VIBRAVID_ALLOW_THEME_UPLOAD)"), status=403)
    uploaded = request.FILES.get("theme_zip")
    if not uploaded:
        return _error(ThemeError("nessun file ricevuto"))
    if not uploaded.name.lower().endswith(".zip"):
        return _error(ThemeError("serve un archivio .zip"))
    try:
        installed = themes.install_zip(uploaded.read())
    except ThemeError as exc:
        return _error(exc)
    except Exception:
        logger.exception("installazione tema fallita")
        return _error(ThemeError("installazione fallita, vedi i log"), status=500)
    return JsonResponse({"success": True, "theme": installed})


@require_http_methods(["POST"])
def theme_install(request: HttpRequest) -> JsonResponse:
    if not _guarded():
        return _error(ThemeError("upload temi disattivato (VIBRAVID_ALLOW_THEME_UPLOAD)"), status=403)
    try:
        installed = themes.install_github(request.POST.get("url", ""))
    except ThemeError as exc:
        return _error(exc)
    except Exception:
        logger.exception("installazione da GitHub fallita")
        return _error(ThemeError("installazione fallita, vedi i log"), status=500)
    return JsonResponse({"success": True, "theme": installed})


@require_http_methods(["GET"])
def theme_starter(request: HttpRequest) -> HttpResponse:
    payload = themes.starter_zip()
    response = HttpResponse(payload, content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="vibravid-theme-starter.zip"'
    return response
