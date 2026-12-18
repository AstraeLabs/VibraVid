# 17.07.26

import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

from flask import Flask, jsonify, request

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bypasser")

app = Flask(__name__)
CHALLENGE_MARKERS = ("just a moment", "attention required", "cf-browser-verification")
DEFAULT_TIMEOUT = 60


def solve_turnstile(url: str, sitekey: str, timeout: int = DEFAULT_TIMEOUT, action: str | None = None):
    from seleniumbase import SB

    render_options = {
        "sitekey": sitekey,
        "appearance": "interaction-only",
        "execution": "execute",
        "theme": "auto",
    }
    if action:
        render_options["action"] = action

    t0 = time.time()
    with SB(uc=True, headless=True, incognito=True, locale="en") as sb:
        sb.uc_open_with_reconnect(url, reconnect_time=4)
        sb.sleep(1)

        sb.execute_script(
            """
            if (!document.getElementById('__bypasser_container')) {
                const d = document.createElement('div');
                d.id = '__bypasser_container';
                d.style.display = 'none';
                document.body.appendChild(d);
            }
            window.__bypasser_token = null;
            window.__bypasser_error = null;
            if (!window.turnstile) {
                const s = document.createElement('script');
                s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                document.head.appendChild(s);
            }
            """
        )

        deadline = time.time() + timeout
        while time.time() < deadline and not sb.execute_script("return !!window.turnstile"):
            sb.sleep(0.5)
        if not sb.execute_script("return !!(window.turnstile && window.turnstile.render)"):
            raise RuntimeError("Turnstile script did not load in time.")

        sb.execute_script(
            f"""
            const id = window.turnstile.render(document.getElementById('__bypasser_container'), Object.assign(
                {json.dumps(render_options)},
                {{
                    callback: (t) => {{ window.__bypasser_token = t; }},
                    'error-callback': () => {{ window.__bypasser_error = 'error'; }},
                    'expired-callback': () => {{ window.__bypasser_error = 'expired'; }},
                }}
            ));
            window.turnstile.execute(id);
            """
        )

        deadline = time.time() + timeout
        token = None
        while time.time() < deadline:
            token = sb.execute_script("return window.__bypasser_token;")
            if token:
                break
            err = sb.execute_script("return window.__bypasser_error;")
            if err:
                raise RuntimeError(f"Turnstile {err}.")
            sb.sleep(0.5)

        if not token:
            raise RuntimeError("Timed out waiting for the Turnstile token.")

        return token, round(time.time() - t0, 1)


@app.route("/solve", methods=["POST"])
def solve():
    data = request.get_json(force=True, silent=True) or {}
    url = data.get("url")
    sitekey = data.get("sitekey")
    action = data.get("action") or None
    timeout = int(data.get("timeout") or DEFAULT_TIMEOUT)

    if not url or not sitekey:
        return jsonify({"status": "error", "message": "Missing 'url' or 'sitekey'."}), 400

    logger.info(f"Solving Turnstile for url={url!r} sitekey={sitekey!r} action={action!r}")
    try:
        token, elapsed = solve_turnstile(url, sitekey, timeout=timeout, action=action)
        logger.info(f"Solved in {elapsed}s")
        return jsonify({"status": "ok", "token": token, "elapsed": elapsed})
    except Exception as e:
        logger.exception("Solve failed")
        return jsonify({"status": "error", "message": str(e)}), 500


def _is_challenge(sb) -> bool:
    title = (sb.cdp.get_title() or "").lower()
    return any(marker in title for marker in CHALLENGE_MARKERS)


def _extract(sb, html: str, rules: dict) -> dict:
    """Pull just the needed values out of the page."""
    out = {}
    for name, rule in (rules or {}).items():
        if not isinstance(rule, dict):
            continue
        if rule.get("css"):
            attr = rule.get("attr")
            elements = sb.cdp.select_all(rule["css"])
            values = [el.attrs.get(attr) if attr else el.text for el in elements]
            out[name] = [v.strip() if isinstance(v, str) else v for v in values if v]
        elif rule.get("regex"):
            matches = re.finditer(rule["regex"], html, re.IGNORECASE | re.DOTALL)
            out[name] = [m.group(1) if m.groups() else m.group(0) for m in matches]
    return out


def fetch_page(url: str, timeout: int = DEFAULT_TIMEOUT, wait_for: str | None = None, extract: dict | None = None, include_html: bool = True):
    from seleniumbase import SB

    t0 = time.time()
    # CDP mode drives Chrome without a webdriver, which is what lets the Cloudflare challenge pass;
    # the plain headless/webdriver path is refused. The window lives in Xvfb (see Dockerfile).
    with SB(uc=True, test=True, headless=False, xvfb=True, incognito=True, locale="en") as sb:
        sb.activate_cdp_mode(url)
        sb.sleep(4)

        deadline = time.time() + timeout
        while _is_challenge(sb) and time.time() < deadline:
            try:
                sb.cdp.solve_captcha()
            except Exception as e:
                logger.debug(f"captcha solve skipped: {e}")
            sb.sleep(5)

        if _is_challenge(sb):
            raise RuntimeError("Cloudflare challenge was not solved in time.")

        if wait_for:
            sb.cdp.wait_for_element_present(wait_for, timeout=max(1, int(deadline - time.time())))

        html = sb.cdp.get_page_source()
        result = {
            "url": sb.cdp.get_current_url(),
            "title": sb.cdp.get_title(),
            "user_agent": sb.cdp.get_user_agent(),
            "cookies": [{"name": c.name, "value": c.value, "domain": c.domain} for c in sb.cdp.get_all_cookies()],
            "extracted": _extract(sb, html, extract),
            "elapsed": round(time.time() - t0, 1),
        }
        if include_html:
            result["html"] = html
        return result


@app.route("/fetch", methods=["POST"])
def fetch():
    """Load a URL in a real browser, ride out the Cloudflare challenge and return what is needed."""
    data = request.get_json(force=True, silent=True) or {}
    url = data.get("url")
    if not url:
        return jsonify({"status": "error", "message": "Missing 'url'."}), 400

    timeout = int(data.get("timeout") or DEFAULT_TIMEOUT)
    logger.info(f"Fetching url={url!r}")
    try:
        result = fetch_page(
            url,
            timeout=timeout,
            wait_for=data.get("wait_for") or None,
            extract=data.get("extract"),
            include_html=data.get("html", True),
        )
        logger.info(f"Fetched in {result['elapsed']}s")
        return jsonify({"status": "ok", **result})
    except Exception as e:
        logger.exception("Fetch failed")
        return jsonify({"status": "error", "message": str(e)}), 500


# ── SpotiFLAC signed-session grant ──────────────────────────────────────────
# SpotiFLAC opens {base}/challenge?id=...&cb=... in a browser; the page itself
# calls /verify with its own cf_clearance cookie and receives {"grant": ...}.
# Watch fetch/XHR for that response so the grant can be handed back to the
# signed-session client (same contract as TURNSTILE_SOLVER_URL/grant).
GRANT_INIT_JS = r"""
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

GRANT_RECT_JS = r"""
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


def _grant_read_js(sb, expression: str):
    try:
        return sb.cdp.evaluate(expression)
    except Exception as exc:
        logger.debug(f"Browser value read failed: {exc}")
        return None


def _grant_turnstile_rect(sb):
    try:
        rect = _grant_read_js(sb, GRANT_RECT_JS)
    except Exception:
        return None
    if not isinstance(rect, dict) or not rect.get("w") or not rect.get("h"):
        return None
    return rect


def _grant_click_widget(sb, rect: dict) -> bool:
    cx = rect["x"] + 28
    cy = rect["y"] + rect["h"] / 2
    try:
        driver = getattr(sb, "driver", None)
        if driver is not None:
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx - 60, "y": cy - 20}
            )
            time.sleep(0.2)
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy}
            )
            time.sleep(0.1)
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1},
            )
            time.sleep(0.1)
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1},
            )
            return True
        sb.cdp.gui_click_x_y(cx, cy)
        return True
    except Exception:
        logger.exception("Turnstile widget click failed")
        return False


def solve_grant(url: str, timeout: int = DEFAULT_TIMEOUT):
    from seleniumbase import SB

    started = time.time()
    with SB(uc=True, headless=True, incognito=True, locale="en") as sb:
        sb.activate_cdp_mode(url)
        sb.sleep(1)
        sb.cdp.evaluate(GRANT_INIT_JS)

        clicks = 0
        last_click = 0.0
        deadline = time.time() + timeout
        while time.time() < deadline:
            grant = _grant_read_js(sb, "window.__vibra_grant")
            if grant:
                return grant, round(time.time() - started, 1)
            if clicks < 3 and (clicks == 0 or time.time() - last_click > 8):
                rect = _grant_turnstile_rect(sb)
                if rect:
                    if _grant_click_widget(sb, rect):
                        clicks += 1
                        logger.info(f"clicked Turnstile checkbox ({clicks}/3)")
                    last_click = time.time()
            sb.sleep(0.5)
    raise RuntimeError("Timed out waiting for the Turnstile grant.")


@app.post("/grant")
def grant():
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "Expected a JSON object."}), 400

    # SpotiFLAC's own client sends {"challenge_url": ...}; our service sends
    # {"url": ..., "sitekey": ..., "timeout": ...}. Accept both.
    url = data.get("url") or data.get("challenge_url")
    if not isinstance(url, str):
        return jsonify({"status": "error", "message": "Missing 'url'."}), 400

    try:
        parsed = urlsplit(url)
    except ValueError:
        return jsonify({"status": "error", "message": "Invalid 'url'."}), 400
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return jsonify({"status": "error", "message": "Expected an absolute HTTPS URL."}), 400

    try:
        timeout = min(max(int(data.get("timeout") or DEFAULT_TIMEOUT), 1), 120)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid 'timeout'."}), 400

    logger.info(f"Solving Turnstile grant for host={parsed.hostname}")
    try:
        value, elapsed = solve_grant(url, timeout=timeout)
        return jsonify({"status": "ok", "grant": value, "elapsed": elapsed})
    except Exception as exc:
        logger.exception("Grant solve failed")
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8192)))
