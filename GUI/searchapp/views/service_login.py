# 06.12.26

import io
import json
import logging
import re
import threading

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_http_methods
from rich.console import Console
from rich.text import Text

from VibraVid.remote import isolation
from VibraVid.remote.models import RemoteError
from VibraVid.remote.server import JobStore, job_runner
from VibraVid.services._base.site_extra_args import (
    get_site_interactive_login,
    get_site_login_status,
    get_site_session_info,
    interactive_login_available,
    resolve_persisted_site_options,
    run_site_logout,
)
from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)
__all__ = ["service_login_start", "service_login_poll", "service_login_answer", "service_logout"]

GUI_USER = "gui"
DEFAULT_WAIT_SECONDS = 15.0
MAX_WAIT_SECONDS = 25.0
OUTPUT_WIDTH = 110
_URL_RE = re.compile(r"https?://(?:(?!&quot;|&#x27;|&lt;|&gt;)[^\s<\"'])+")
_jobs = JobStore()
_site_jobs: dict[str, str] = {}  # site -> id of its login job: one at a time per site
_site_jobs_lock = threading.Lock()


def _json_body(request: HttpRequest) -> dict:
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _error(message: str, status: int) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


def _output_html(chunks: list[str]) -> str:
    """The job's console output (ANSI) as HTML: rich escapes the text, links become clickable."""
    if not chunks:
        return ""
    console = Console(record=True, file=io.StringIO(), width=OUTPUT_WIDTH, force_terminal=True, color_system="truecolor")
    for chunk in chunks:
        console.print(Text.from_ansi(chunk), end="\n" if chunk.endswith("\n") else "", soft_wrap=True)  # from_ansi drops the final newline
    html = console.export_html(inline_styles=True, code_format="{code}")
    return _URL_RE.sub(lambda m: f'<a href="{m.group(0)}" target="_blank" rel="noopener noreferrer">{m.group(0)}</a>', html)


def _get_job(job_id: str):
    return _jobs.get(job_id, GUI_USER, "", bind_to_ip=False)


def _forget_site_job(job_id: str) -> None:
    with _site_jobs_lock:
        for site, running in list(_site_jobs.items()):
            if running == job_id:
                del _site_jobs[site]


@require_http_methods(["POST"])
def service_login_start(request: HttpRequest) -> JsonResponse:
    """{"site"} -> {"job_id"}: start the site's interactive login, or hand back the one already running for it."""
    site = str(_json_body(request).get("site") or "").strip()
    if not site:
        return _error("Missing 'site'", 400)
    try:
        hook = get_site_interactive_login(site)
        available = hook is not None and interactive_login_available(site)
    except Exception:
        logger.exception(f"Could not load the login of {site}")
        return _error(f"Could not load the login of {site}: details in the Logs page", 500)
    if not available:
        return _error(f"{site} has no device pairing or interactive login (with its current options)", 404)

    with _site_jobs_lock:
        running = _site_jobs.get(site)
        if running:
            try:
                if not _get_job(running).finished:
                    return JsonResponse({"job_id": running, "resumed": True})
            except RemoteError:
                pass

        isolation.install_guards()  # idempotent; the remote API's import already installs them in the GUI
        try:
            job = _jobs.create(GUI_USER, request.META.get("REMOTE_ADDR", ""), None, job_runner(site, resolve_persisted_site_options(site), hook))
        except RemoteError as exc:
            return _error(exc.message, exc.status or 500)
        _site_jobs[site] = job.id

    logger.info(f"Started the interactive login of {site} (job {job.id[:6]}...)")
    return JsonResponse({"job_id": job.id})


@require_http_methods(["GET", "DELETE"])
def service_login_poll(request: HttpRequest, job_id: str) -> JsonResponse:
    """GET: what happened since the last poll (long poll, ``?wait=`` up to 25 s). DELETE: cancel the login."""
    try:
        wait = max(0.0, min(float(request.GET.get("wait", DEFAULT_WAIT_SECONDS)), MAX_WAIT_SECONDS))
    except ValueError:
        wait = DEFAULT_WAIT_SECONDS
    try:
        job = _get_job(job_id)
    except RemoteError as exc:
        return _error(exc.message, exc.status or 500)

    if request.method == "DELETE":
        job.abort()
        _jobs.close(job)
        _forget_site_job(job_id)
        return JsonResponse({"cancelled": True})

    state = job.poll(wait)
    if state["done"]:
        _jobs.close(job)
        _forget_site_job(job_id)
    state["output_html"] = _output_html(state.pop("output"))
    return JsonResponse(state)


@require_http_methods(["POST"])
def service_login_answer(request: HttpRequest, job_id: str) -> JsonResponse:
    """{"answer"}: the answer to the question the service is waiting on."""
    try:
        _get_job(job_id).answer(str(_json_body(request).get("answer", "")))
    except RemoteError as exc:
        return _error(exc.message, exc.status or 500)
    return JsonResponse({"accepted": True})


@require_http_methods(["POST"])
def service_logout(request: HttpRequest) -> JsonResponse:
    """{"site"}: clear saved session(s) for the service and return refreshed login/session state."""
    site = str(_json_body(request).get("site") or "").strip()
    if not site:
        return _error("Missing 'site'", 400)
    try:
        ok = run_site_logout(site)
        config_manager.reload_login_only()
        login = get_site_login_status(site)
        session = get_site_session_info(site)
    except Exception:
        logger.exception(f"Could not log out of {site}")
        return _error(f"Could not log out of {site}: details in the Logs page", 500)
    return JsonResponse({"ok": bool(ok), "site": site, "login": login, "session": session})
