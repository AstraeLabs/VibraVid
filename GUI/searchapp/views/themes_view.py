# 29.11.26

import logging

from django.http import HttpRequest, HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .. import security, themes
from ..security import require_theme_upload
from ..themes import ThemeError

logger = logging.getLogger(__name__)

__all__ = [
    "theme_css", "theme_asset", "theme_list", "theme_activate", "theme_delete", "theme_upload", "theme_install",
    "theme_starter",
]
# A theme file opened on its own (an SVG, say) gets no script and no access to the page it came from
ASSET_CSP = "default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self'; sandbox"


def _refused(exc: ThemeError) -> JsonResponse:
    return JsonResponse({"success": False, "error": exc.message}, status=exc.status)


def _failed(what: str) -> JsonResponse:
    logger.exception("Theme %s failed", what)
    return JsonResponse({"success": False, "error": "The operation failed, see the log."}, status=500)


@require_http_methods(["GET"])
def theme_css(request: HttpRequest) -> HttpResponse:
    """The active theme's stylesheet: a redirect to the theme's own folder, so its relative url()s resolve there."""
    sheet = themes.active_stylesheet()
    if sheet is None:
        response = HttpResponse(b"/* VibraVid Classic: no overrides */\n", content_type="text/css; charset=utf-8")
        response["Cache-Control"] = "no-cache"
        return response
    theme_id, css, version = sheet
    return redirect(f"{reverse('theme_asset', kwargs={'theme_id': theme_id, 'path': css})}?v={version}")


@require_http_methods(["GET"])
def theme_asset(request: HttpRequest, theme_id: str, path: str) -> HttpResponse:
    try:
        target, content_type = themes.asset(theme_id, path)
        stat = target.stat()
    except ThemeError as exc:
        return HttpResponse(exc.message, status=exc.status, content_type="text/plain; charset=utf-8")
    except OSError:
        return HttpResponse("File not found in the theme.", status=404, content_type="text/plain; charset=utf-8")

    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
    if request.headers.get("If-None-Match") == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(target.read_bytes(), content_type=content_type)
    response["ETag"] = etag
    response["Cache-Control"] = "no-cache"  # revalidated each time: a reinstalled theme shows up at once
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = ASSET_CSP
    return response


@require_http_methods(["GET"])
def theme_list(request: HttpRequest) -> JsonResponse:
    return JsonResponse({
        "success": True,
        "active": themes.active_id(),
        "upload_allowed": security.theme_upload_allowed(),
        "themes": themes.installed(),
    })


@require_http_methods(["POST"])
def theme_activate(request: HttpRequest) -> JsonResponse:
    try:
        active = themes.set_active(request.POST.get("id", ""))
    except ThemeError as exc:
        return _refused(exc)
    except OSError:
        return _failed("activation")
    return JsonResponse({"success": True, "active": active})


@require_http_methods(["POST"])
@require_theme_upload
def theme_delete(request: HttpRequest) -> JsonResponse:
    try:
        deleted = themes.delete(request.POST.get("id", ""))
    except ThemeError as exc:
        return _refused(exc)
    except OSError:
        return _failed("deletion")
    return JsonResponse({"success": True, "deleted": deleted})


@require_http_methods(["POST"])
@require_theme_upload
def theme_upload(request: HttpRequest) -> JsonResponse:
    uploaded = request.FILES.get("theme_zip")
    if not uploaded:
        return _refused(ThemeError("No file received."))
    if not uploaded.name.lower().endswith(".zip"):
        return _refused(ThemeError("A .zip archive is needed."))
    if uploaded.size > themes.MAX_ARCHIVE_BYTES:
        return _refused(ThemeError(f"The archive is too large (max {themes.MAX_ARCHIVE_BYTES // (1024 * 1024)} MB).", status=413))
    try:
        installed = themes.install_zip(uploaded.read())
    except ThemeError as exc:
        return _refused(exc)
    except Exception:
        return _failed("installation from a ZIP")
    return JsonResponse({"success": True, "theme": installed})


@require_http_methods(["POST"])
@require_theme_upload
def theme_install(request: HttpRequest) -> JsonResponse:
    try:
        installed = themes.install_github(request.POST.get("url", ""))
    except ThemeError as exc:
        return _refused(exc)
    except Exception:
        return _failed("installation from GitHub")
    return JsonResponse({"success": True, "theme": installed})


@require_http_methods(["GET"])
def theme_starter(request: HttpRequest) -> HttpResponse:
    response = HttpResponse(themes.starter_zip(), content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="vibravid-theme-starter.zip"'
    return response
