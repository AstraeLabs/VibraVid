"""In-process Turnstile solver based on seleniumbase (Pure CDP mode).

SpotiFLAC's built-in solver drives pydoll and works inside the Docker image, but
outside it the off-screen Chromium window is challenged far more often and the
download then silently falls back to a lossy source. seleniumbase drives a real
browser over the Chrome DevTools Protocol, headless, in this very process: no
helper service, no open port, nothing left running after the download.

Pure CDP mode (``seleniumbase.sb_cdp``) is used instead of ``SB(uc=True)``
because undetected mode refuses to run with Edge, while Pure CDP works with any
Chromium-based browser (Chrome, Edge, Brave, chromium) the user already has.

This module only depends on seleniumbase; pydoll is not imported.
"""

import json
import logging
import os
import time
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 75

#: Captures the ``grant`` the challenge page receives from its own /verify call,
#: both through fetch() and XMLHttpRequest. ``window.close`` is stubbed so the
#: page cannot tear the tab down before we read the value back.
_GRANT_INIT_JS = r"""
window.__vibra_grant = null;
if (!window.__vibra_hooked) {
    window.__vibra_hooked = true;
    const origFetch = window.fetch;
    if (origFetch) {
        window.fetch = async function () {
            const response = await origFetch.apply(this, arguments);
            try {
                response.clone().text().then(function (text) {
                    try {
                        const data = JSON.parse(text);
                        if (data && data.grant) { window.__vibra_grant = data.grant; }
                    } catch (e) {}
                }).catch(function () {});
            } catch (e) {}
            return response;
        };
    }
    const origSend = window.XMLHttpRequest.prototype.send;
    window.XMLHttpRequest.prototype.send = function () {
        this.addEventListener('load', function () {
            try {
                const data = JSON.parse(this.responseText);
                if (data && data.grant) { window.__vibra_grant = data.grant; }
            } catch (e) {}
        });
        return origSend.apply(this, arguments);
    };
}
window.close = function () {};
"""


def available() -> bool:
    """True when seleniumbase can be imported (browser presence is checked lazily)."""
    try:
        import seleniumbase  # noqa: F401
    except Exception:
        return False
    return True


_CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)
_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/microsoft-edge",
    "/usr/bin/microsoft-edge-stable",
)


def _preferred_browser() -> str:
    """``SPOTIFLAC_SOLVER_BROWSER`` override, else installed Chrome, else Edge."""
    override = (os.environ.get("SPOTIFLAC_SOLVER_BROWSER") or "").strip().lower()
    if override:
        return override
    if any(os.path.exists(path) for path in _CHROME_PATHS):
        return "chrome"
    if any(os.path.exists(path) for path in _EDGE_PATHS):
        return "edge"
    return ""


def _read_grant(sb):
    try:
        return sb.evaluate("window.__vibra_grant")
    except Exception as exc:
        logger.debug(f"[spotiflac] grant read failed: {exc}")
        return None


def _install_persistent_hook(sb) -> None:
    """Install the grant hook before every document (survives challenge navigation)."""
    from mycdp import page as cdp_page

    sb.loop.run_until_complete(sb.page.send(cdp_page.enable()))
    sb.loop.run_until_complete(sb.page.send(cdp_page.add_script_to_evaluate_on_new_document(_GRANT_INIT_JS)))


def _watch_network_grant(sb, found: dict) -> None:
    """Also capture the grant from the /verify JSON response body."""
    from mycdp import network as cdp_network

    def _on_response(event) -> None:
        try:
            response = getattr(event, "response", None)
            mime = (getattr(response, "mime_type", "") or "").lower()
            if "json" not in mime:
                return
            body, _b64 = sb.loop.run_until_complete(sb.page.send(cdp_network.get_response_body(event.request_id)))
            if not body:
                return
            data = json.loads(body)
            if isinstance(data, dict):
                for key in ("grant", "token", "code"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        if not found.get("grant"):
                            found["grant"] = value.strip()
                        return
        except Exception:
            pass

    sb.loop.run_until_complete(sb.page.send(cdp_network.enable()))
    sb.page.add_handler(cdp_network.ResponseReceived, _on_response)


def _turnstile_rect(sb):
    """Widget rectangle, walking shadow roots where Turnstile hides its iframe."""
    script = r"""
    (function () {
        const selectors = [
            'iframe[src*="challenges.cloudflare.com"]',
            '.cf-turnstile',
            '[data-sitekey]',
        ];
        const seen = new Set();
        function walk(root) {
            if (!root || seen.has(root)) return null;
            seen.add(root);
            for (const selector of selectors) {
                for (const el of root.querySelectorAll(selector)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 50 && r.height > 20) {
                        return {x: r.x, y: r.y, w: r.width, h: r.height};
                    }
                }
            }
            for (const el of root.querySelectorAll('*')) {
                if (el.shadowRoot) {
                    const found = walk(el.shadowRoot);
                    if (found) return found;
                }
            }
            return null;
        }
        return walk(document);
    })();
    """
    try:
        rect = sb.evaluate(script)
    except Exception as exc:
        logger.debug(f"[spotiflac] Turnstile rect probe failed: {exc}")
        return None
    if not isinstance(rect, dict) or not rect.get("w") or not rect.get("h"):
        return None
    return rect


def _click_widget(sb, rect: dict) -> bool:
    """Click the checkbox inside the widget via CDP mouse events."""
    import mycdp.input_ as cdp_input

    cx = rect["x"] + 28
    cy = rect["y"] + rect["h"] / 2

    def _send(event) -> None:
        sb.loop.run_until_complete(sb.page.send(event))

    try:
        _send(cdp_input.dispatch_mouse_event("mouseMoved", x=cx - 60, y=cy - 20))
        time.sleep(0.2)
        _send(cdp_input.dispatch_mouse_event("mouseMoved", x=cx, y=cy))
        time.sleep(0.1)
        _send(cdp_input.dispatch_mouse_event("mousePressed", x=cx, y=cy, button="left", click_count=1))
        time.sleep(0.1)
        _send(cdp_input.dispatch_mouse_event("mouseReleased", x=cx, y=cy, button="left", click_count=1))
        return True
    except Exception:
        logger.exception("[spotiflac] Turnstile widget click failed")
        return False


def _suppress_cdp_event_noise() -> None:
    """Raise ``uc.connection`` to WARNING: mycdp logs unknown CDP events as info noise."""
    noisy = logging.getLogger("uc.connection")
    if noisy.level < logging.WARNING:
        noisy.setLevel(logging.WARNING)


def solve_grant(url: str, timeout: int = DEFAULT_TIMEOUT) -> tuple[str, str]:
    """Open *url* headless, let the challenge run and return ``(token, grant)``.

    The challenge page posts its own verification and receives a ``grant`` in the
    JSON answer; that value is what SpotiFLAC's signed-session flow needs, so it
    is captured straight from the page instead of being recomputed.
    """
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Expected an absolute HTTPS URL, got {url!r}")

    _suppress_cdp_event_noise()

    from seleniumbase import sb_cdp

    kwargs = {"headless": True, "incognito": True}
    browser = _preferred_browser()
    if browser:
        kwargs["browser"] = browser

    started = time.time()
    deadline = started + max(1, int(timeout))
    sb = sb_cdp.Chrome("about:blank", **kwargs)
    found: dict[str, str] = {}
    try:
        # Hooks must be in place before the challenge document loads, otherwise
        # the /verify response arrives before any wrapper is installed.
        _install_persistent_hook(sb)
        _watch_network_grant(sb, found)
        sb.goto(url)
        sb.sleep(2.5)

        clicks = 0
        last_click = 0.0
        while time.time() < deadline:
            grant = found.get("grant") or _read_grant(sb)
            if grant:
                logger.info(f"[spotiflac] seleniumbase solver got the grant in {time.time() - started:.1f}s")
                return "", grant
            if clicks < 3 and (clicks == 0 or time.time() - last_click > 8):
                rect = _turnstile_rect(sb)
                if rect and _click_widget(sb, rect):
                    clicks += 1
                    last_click = time.time()
                    logger.info(f"[spotiflac] clicked the Turnstile checkbox ({clicks}/3)")
            sb.sleep(0.5)
    finally:
        try:
            sb.quit()
        except Exception:
            logger.debug("[spotiflac] could not close the solver browser cleanly")

    raise RuntimeError("The seleniumbase Turnstile solver timed out without a grant.")
