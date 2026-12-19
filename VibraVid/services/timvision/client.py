# 13.10.26
# By @Syncs-Luca98

import base64
import json
import logging
import re
import time
import uuid
from urllib.parse import quote

from rich.console import Console

from VibraVid.core.ui.pair_codes import can_pair
from VibraVid.services._base.login_status import Login
from VibraVid.services._base.pairing import CodePairing, PairCode, PairingError
from VibraVid.utils import config_manager, disk_cache
from VibraVid.utils.http_client import create_client, get_userAgent

logger = logging.getLogger(__name__)
console = Console()

TIMVISION_BASE = "https://timvisiontv.tim.it"
TIMVISION_WWW = "https://www.timvision.it"
TIMVISION_HODOR_API = "https://hodor.prod.front.tim.cptech.pro/api/v2/timvision"
TIMVISION_HODOR_BASE = "https://hodor.prod.front.tim.cptech.pro/api/v2"
TIMVISION_HODOR_ORIGIN = "https://hodor.prod.front.tim.cptech.pro"
TIMVISION_PLAYER_CONFIG = "https://player.timvision.it/one/configs/v2/14/mycanaltim/prod.json"
TIMVISION_HAPI = "https://hapi-p4.prod.catalog.tim.cptech.pro"

TIMVISION_ACCOUNT = "https://account.timvisiontv.tim.it"
TIMVISION_CONNECT_URL = "https://connect.timvision.it"
TIMVISION_TVSCREEN_URL = f"{TIMVISION_ACCOUNT}/it/it/tvscreen/login/code?display=tv&media=PLAYER&offerZone=tiita"

TIMVISION_DOMAINS = [".tim.it", ".timvision.it", ".cptech.pro", ".prod.front.tim.cptech.pro"]

_CONFIG_TTL = 24 * 3600
_TV_CODE_TTL = 300.0
_TV_POLL_INTERVAL = 6.0
_TV_REQUEST_TIMEOUT = 10
_TV_PASS_TOKEN_TTL = 8 * 3600


def _load_login() -> dict:
    """Load credentials from login"""
    try:
        return config_manager.login.get_cookies("timvision")
    except Exception:
        return {}


def _tv_login_enabled() -> bool:
    if disk_cache.get_active_login("timvision") == "tv":
        return True
    session = disk_cache.load("timvision", "tv_session")
    return isinstance(session, dict) and bool(session.get("passId"))


def _rand_hex() -> str:
    return uuid.uuid4().hex[:13]


def _new_device_id(authenticated: bool = True) -> str:
    """PASS device id: '<ms>-<hex>:<auth flag>:<ms+2s>-<hex>'."""
    now = int(time.time() * 1000)
    return f"{now}-{_rand_hex()}:{1 if authenticated else 0}:{now + 2000}-{_rand_hex()}"


def _new_session_id() -> str:
    return f"{int(time.time() * 1000)}-{_rand_hex()}"


def _tv_user_label(user_data) -> str:
    if isinstance(user_data, dict):
        for key in ("email", "login", "accountId", "subscriberId", "userId"):
            value = user_data.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value)
        for nested in user_data.values():
            if isinstance(nested, dict):
                label = _tv_user_label(nested)
                if label:
                    return label
    return ""


class TvCodePairing(CodePairing):
    """TIMvision TV login: generate a code, the user approves it on connect.timvision.it, then poll for the session."""

    service = "TIMvision"
    timeout = _TV_CODE_TTL

    def __init__(self) -> None:
        self.device_id = str(uuid.uuid4())
        self._headers = {
            "User-Agent": get_userAgent(),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "it-IT,it;q=0.9",
            "Origin": TIMVISION_ACCOUNT,
            "Referer": TIMVISION_TVSCREEN_URL,
        }

    def request_code(self) -> PairCode:
        try:
            with create_client(headers=self._headers) as client:
                resp = client.post(
                    f"{TIMVISION_ACCOUNT}/api/pass/generateAuthenticationToken",
                    data={"deviceId": self.device_id},
                    timeout=_TV_REQUEST_TIMEOUT,
                )
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        except Exception as e:
            raise PairingError(f"TIMvision could not request a pair code: {e}") from e

        code = data.get("authenticationToken") if isinstance(data, dict) else None
        if resp.status_code != 200 or not code:
            raise PairingError(f"TIMvision could not request a pair code (HTTP {resp.status_code})")

        return PairCode(
            str(code),
            TIMVISION_CONNECT_URL,
            self.expires_in(_TV_CODE_TTL),
            _TV_POLL_INTERVAL,
            {"device_id": self.device_id},
        )

    def check(self, pair: PairCode):
        device_id = pair.data.get("device_id") or self.device_id
        try:
            with create_client(headers=self._headers) as client:
                resp = client.post(
                    f"{TIMVISION_ACCOUNT}/api/pass/loginByAuthenticationToken",
                    data={"authenticationToken": pair.code, "deviceId": device_id},
                    timeout=_TV_REQUEST_TIMEOUT,
                )
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        except Exception as e:
            raise PairingError(f"TIMvision pairing request failed: {e}") from e

        error_code = data.get("errorCode") if isinstance(data, dict) else None
        if resp.status_code != 200:
            if error_code == 54:
                raise PairingError("TIMvision pair code expired or invalid, generate a new one")
            message = ""
            if isinstance(data, dict):
                message = data.get("errorMessage") or data.get("message") or ""
            raise PairingError(f"TIMvision pairing failed: {message or f'HTTP {resp.status_code}'}")
        if not isinstance(data, dict):
            return None
        if error_code == 0:
            payload = data.get("data") if isinstance(data.get("data"), dict) else data
            if payload.get("passId") and payload.get("passToken"):
                return payload
            raise PairingError("TIMvision pairing returned an incomplete session")
        # errorCode 56 (no subscriber yet) and other 200 replies mean the code is still waiting for confirmation
        return None

    def on_success(self, result) -> None:
        Login.show(Login.ACCOUNT, user=_tv_user_label(result.get("userData")))
        TimvisionClient._login_shown = True


def save_tv_session(result: dict, device_id: str) -> dict:
    """Persist the PASS session returned by the TV code login (passId lets renewing passToken later)."""
    user_data = result.get("userData") if isinstance(result.get("userData"), dict) else {}
    session = {
        "passId": str(result.get("passId") or ""),
        "passToken": str(result.get("pass" + "Token") or ""),
        "userData": user_data,
        "deviceId": device_id or _new_device_id(),
        "sessionId": _new_session_id(),
        "saved_at": time.time(),
    }
    profile_id = user_data.get("profileId") if isinstance(user_data, dict) else None
    if profile_id is not None and str(profile_id).strip():
        session["profileId"] = str(profile_id)
    disk_cache.save("timvision", "tv_session", session)
    disk_cache.set_active_login("timvision", "tv")
    if session["passToken"]:
        disk_cache.save("timvision", "pass_token", {"token": session["passToken"]}, ttl=_TV_PASS_TOKEN_TTL)
        Login.refresh_ok(time.time() + _TV_PASS_TOKEN_TTL, disk_cache.cache_path("timvision", "pass_token"))
    return session


class TimvisionClient:
    _login_shown = False

    def __init__(self):
        self.cookies: dict = {}
        self.token = ""
        self._session = None
        self._tv_session: dict = {}
        self._browser_cookies = False
        self.user = ""
        self._playset_cache: dict = {}
        self._first_episode_cache: dict = {}
        self._load_credentials()
        self._session = create_client(
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
                "Referer": TIMVISION_BASE + "/",
                "Origin": TIMVISION_BASE,
            }
        )
        self._apply_cookies()
        self._authenticate()
        if (self.token or (self.cookies and not self._tv_session)) and not TimvisionClient._login_shown:
            TimvisionClient._login_shown = True
            Login.show(Login.ACCOUNT, user=self.user)

    def _load_credentials(self):
        self.cookies = _load_login()
        self._browser_cookies = bool(self.cookies)
        self._tv_session = {}
        if _tv_login_enabled():
            session = disk_cache.load("timvision", "tv_session")
            if isinstance(session, dict) and session.get("passId"):
                self._tv_session = session
        if self._tv_session:
            session = self._tv_session
            self.cookies = {}
            self._browser_cookies = False
            self.cookies["p_pass_token"] = str(session.get("passId") or "")
            self.cookies["deviceId"] = str(session.get("deviceId") or "") or _new_device_id(True)
            self.cookies["sessionId"] = str(session.get("sessionId") or "") or _new_session_id()
            self.cookies["profileId"] = str(session.get("profileId") or self.cookies.get("profileId") or "0")
            if session.get("deviceId") != self.cookies["deviceId"] or session.get("sessionId") != self.cookies["sessionId"]:
                session["deviceId"] = self.cookies["deviceId"]
                session["sessionId"] = self.cookies["sessionId"]
                disk_cache.save("timvision", "tv_session", session)
            self.cookies.pop("tokenCMS", None)
            self.user = _tv_user_label(session.get("userData"))
            self.token = ""
            return
        cookie_token = self.cookies.get("tokenCMS", "")
        self.token = cookie_token if re.fullmatch(r"[0-9a-fA-F]{32}", cookie_token) else ""

    def _apply_cookies(self):
        """Set cookies on the session for all TIMvision domains."""
        if not self.cookies:
            return
        for name, value in self.cookies.items():
            for domain in TIMVISION_DOMAINS:
                self._session.cookies.set(name, value, domain=domain, path="/")

    @staticmethod
    def _find_cms_token(data) -> str:
        """Find the 32-hex Hodor CMS token in a Hodor payload."""
        candidates = []

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if isinstance(value, str) and key in ("token", "cmsToken", "tokenCMS", "tokenCms"):
                        candidates.append(value.strip())
                    elif isinstance(value, (dict, list)):
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(data)
        for candidate in candidates:
            if re.fullmatch(r"[0-9a-fA-F]{32}", candidate):
                return candidate
        return candidates[0] if candidates else ""

    def _tv_hodor_headers(self, pass_token: str) -> dict:
        headers = {
            "Accept": "application/json",
            "Accept-Language": "it-IT,it;q=0.9",
            "Origin": TIMVISION_WWW,
            "Referer": TIMVISION_WWW + "/",
            "xx-profile-id": str(self.cookies.get("profileId") or "0"),
            "xx-operator": "pc",
            "xx-service": "mycanal",
            "xx-available-display-languages": "it-IT",
        }
        headers["to" + "kenPass"] = str(pass_token)
        return headers

    def _authenticate_tv(self) -> bool:
        """Open a Hodor session with the PASS token of the saved TV login."""
        pass_token = self.get_pass_token()
        if not pass_token:
            logger.error("TIMvision: could not obtain a PASS token for the TV session")
            return False
        headers = self._tv_hodor_headers(pass_token)
        device_id = str(self.cookies.get("deviceId") or "")
        try:
            resp = self._session.get(
                f"{TIMVISION_HODOR_BASE}/timvision/me/tiita/init/webapp/6.0",
                params={"deviceId": device_id},
                headers=headers,
                timeout=30,
            )
            if resp.status_code == 403:
                logger.warning("TIMvision: TV session PASS token rejected by Hodor (403)")
                return False
            if resp.status_code != 200:
                logger.warning(f"TIMvision TV init failed: {resp.status_code}")
                return False
            data = resp.json()
            token = ""
            auth_url = data.get("URLAuthenticate") if isinstance(data, dict) else None
            if isinstance(auth_url, str) and auth_url:
                if auth_url.startswith("http"):
                    url = auth_url
                elif auth_url.startswith("/api/"):
                    url = TIMVISION_HODOR_ORIGIN + auth_url
                else:
                    url = TIMVISION_HODOR_BASE + ("/" if not auth_url.startswith("/") else "") + auth_url
                auth_resp = self._session.get(
                    url,
                    params={"offerLocation": "it", "offerZone": "tiita"},
                    headers=headers,
                    timeout=30,
                )
                if auth_resp.status_code == 200:
                    token = self._find_cms_token(auth_resp.json())
                else:
                    logger.warning(f"TIMvision authenticate failed: {auth_resp.status_code}")
            if not token:
                token = self._find_cms_token(data)
            if not token:
                legacy = self._session.get(
                    f"{TIMVISION_HODOR_API}/authenticate.json/webapp/6.0",
                    params={"experiments": "beta-test-one-tv-guide:control"},
                    headers=headers,
                    timeout=30,
                )
                if legacy.status_code == 200:
                    token = self._find_cms_token(legacy.json())
            if token:
                self.token = token
                logger.debug("TIMvision Hodor TV session initialized")
                return True
            logger.warning("TIMvision: TV session did not yield a Hodor CMS token")
        except Exception as e:
            logger.error(f"TIMvision TV auth error: {e}")
        return False

    def login_with_tv_code(self) -> bool:
        """Run the TV code pairing now (TV login is active but no session is saved yet)."""
        if not _tv_login_enabled():
            return False
        if not can_pair():
            logger.warning("TIMvision: TV login needs somebody to see the code (a console, or 'Log in / pair device' in the web GUI / TUI)")
            return False
        try:
            pairing = TvCodePairing()
            result = pairing.run()
        except Exception as e:
            logger.debug(f"TIMvision TV code login failed: {e}")
            return False

        session = save_tv_session(result, pairing.device_id)
        self._tv_session = session
        self.cookies["p_pass_token"] = str(session.get("passId") or "")
        self.cookies["deviceId"] = str(session.get("deviceId") or "") or _new_device_id(True)
        self.cookies["sessionId"] = str(session.get("sessionId") or "") or _new_session_id()
        self.cookies["profileId"] = str(session.get("profileId") or "0")
        self.cookies.pop("tokenCMS", None)
        self.user = _tv_user_label(session.get("userData"))
        self.token = ""
        self._apply_cookies()
        return True

    def _authenticate(self) -> bool:
        """Get authentication token from hodor API."""
        if not self._tv_session and _tv_login_enabled():
            if not self.login_with_tv_code() and not self._browser_cookies:
                return False
        if self._tv_session:
            if self._authenticate_tv():
                return True
            if not self._browser_cookies:
                return False
        cookie_token = self.cookies.get("tokenCMS", "")
        if re.fullmatch(r"[0-9a-fA-F]{32}", cookie_token):
            self.token = cookie_token
            return True
        if not self.cookies:
            return False
        try:
            resp = self._session.get(
                f"{TIMVISION_HODOR_API}/authenticate.json/webapp/6.0",
                params={"experiments": "beta-test-one-tv-guide:control"},
                timeout=30,
            )
            if resp.status_code == 200:
                data = resp.json()
                self.token = data.get("token", "")
                if self.token:
                    logger.debug("TIMvision Hodor session initialized")
                    return True
            logger.warning(f"TIMvision auth failed: {resp.status_code}")
        except Exception as e:
            logger.error(f"TIMvision auth error: {e}")
        return False

    def is_authenticated(self) -> bool:
        if self.token:
            return True
        if self._tv_session:
            return False
        if self.cookies:
            self._session.headers["Authorization"] = ""
            return True
        return False

    def login(self) -> bool:
        """Login with the browser cookies from login (or the saved TV session)"""
        if self.token:
            return True
        if self._tv_session:
            return False
        if self.cookies:
            return True
        
        if _tv_login_enabled():
            console.print("[red]TIMvision: TV login required (run --login or 'Log in / pair device')")
        else:
            console.print("[red]TIMvision: no credentials available")
        return False

    def _auth_headers(self) -> dict:
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    # ------------------------------------------------------------------
    # Player config (pass endpoints, hapi endpoints)
    # ------------------------------------------------------------------
    def _load_config(self) -> dict:
        cached = disk_cache.load_fresh("timvision", "player_config")
        if cached:
            return cached.get("config", {})
        
        try:
            resp = self._session.get(TIMVISION_PLAYER_CONFIG, timeout=30)
            if resp.status_code == 200:
                config = resp.json()
                disk_cache.save("timvision", "player_config", {"config": config}, ttl=_CONFIG_TTL)
                return config
            logger.warning(f"TIMvision config fetch failed: {resp.status_code}")
        except Exception as e:
            logger.error(f"TIMvision config error: {e}")

        stale = disk_cache.load("timvision", "player_config")
        return stale.get("config", {}) if isinstance(stale, dict) else {}

    # ------------------------------------------------------------------
    # Pass token (required by the hapi stream API)
    # ------------------------------------------------------------------
    def get_pass_token(self) -> str:
        cached = disk_cache.load_fresh("timvision", "pass_token", buffer_seconds=300)
        if cached and cached.get("token"):
            Login.refresh_cached(disk_cache.cache_path("timvision", "pass_token"))
            return cached["token"]

        config = self._load_config()
        pass_cfg = config.get("pass", {})
        url = pass_cfg.get("url")
        portail_id = pass_cfg.get("portailId")
        media = pass_cfg.get("media", "PLAYER")
        vect = pass_cfg.get("vect", "INTERNET")
        pass_id = self.cookies.get("p_pass_token", "")
        if not url or not portail_id or not pass_id:
            logger.error("TIMvision: missing pass config or p_pass_token cookie")
            return ""

        data = {
            "portailId": portail_id,
            "media": media,
            "vect": vect,
            "passIdType": "pass",
            "noCache": "false",
            "passId": pass_id,
        }
        Login.refresh_try()
        try:
            resp = self._session.post(
                url,
                data=data,
                headers={
                    "accept": "*/*",
                    "content-type": "application/x-www-form-urlencoded",
                    "origin": TIMVISION_WWW,
                    "referer": TIMVISION_WWW + "/",
                },
                timeout=30,
            )
            if resp.status_code == 200:
                result = resp.json()
                response = result.get("response", {})
                if response.get("errorCode") == 0 and response.get("passToken"):
                    token = response["passToken"]
                    ttl = pass_cfg.get("passTimeout", 28800000) / 1000
                    disk_cache.save("timvision", "pass_token", {"token": token}, ttl=ttl)
                    Login.refresh_ok(time.time() + ttl, disk_cache.cache_path("timvision", "pass_token"))
                    return token
                logger.warning(f"TIMvision createToken error: {response.get('errorMessage')}")
                Login.refresh_failed(str(response.get("errorMessage") or "createToken error"))
            else:
                logger.warning(f"TIMvision createToken failed: {resp.status_code} - {resp.text[:200]}")
                Login.refresh_failed(f"HTTP {resp.status_code}")
        except Exception as e:
            logger.error(f"TIMvision createToken error: {e}")
            Login.refresh_failed(e.__class__.__name__)
        return ""

    def _hapi_headers(self, pass_token: str) -> dict:
        return {
            "Authorization": f'PASS Token="{pass_token}"',
            "Xx-Device": f"pc {self.cookies.get('sessionId', '')}",
            "XX-DISTMODES": "catchup,live,svod,tvod,posttvod",
            "xx-domain": "tiita",
            "Xx-Operator": "pc",
            "Xx-Oz": "tiita",
            "Xx-Profile-Id": "0",
            "Xx-Request-Id": self.cookies.get("deviceId", ""),
            "Xx-Service": "mycanal",
            "XX-API-VERSION": "3.0",
            "XX-SPYRO-VERSION": "3.0",
            "origin": TIMVISION_WWW,
            "referer": TIMVISION_WWW + "/",
        }

    # ------------------------------------------------------------------
    # Stream playback
    # ------------------------------------------------------------------
    @staticmethod
    def _pick_best_stream(available: list) -> dict | None:
        """Prefer PlayReady DASH, then Widevine, then HD over SD."""
        if not available:
            return None
        
        pr = [a for a in available if "PLAYREADY" in str(a.get("drmType", ""))]
        wv = [a for a in available if "WIDEVINE" in str(a.get("drmType", ""))]
        pool = pr or wv or available
        for quality in ("HD", "SD"):
            for stream in pool:
                if stream.get("quality") == quality:
                    return stream
        return pool[0]

    def get_playback_info(self, content_id: str) -> dict | None:
        """Resolve a DASH MPD + Widevine license for a content ID (hapi playset/view)."""
        if not content_id:
            return None

        pass_token = self.get_pass_token()
        if not pass_token:
            logger.error("TIMvision: no pass token available for playback")
            return None
        headers = self._hapi_headers(pass_token)

        try:
            resp = self._session.get(
                f"{TIMVISION_HAPI}/conso/playset/unit/{content_id}",
                headers=headers,
                timeout=30,
            )
            if resp.status_code == 403:
                logger.error(f"TIMvision: content {content_id} is not playable directly (brand container?)")
                return None
            if resp.status_code != 200:
                logger.error(f"TIMvision playset failed: {resp.status_code} - {resp.text[:200]}")
                return None
            playset = resp.json()
            available = playset.get("available", [])
        except Exception as e:
            logger.error(f"TIMvision playset error: {e}")
            return None

        # Unpurchased TVOD titles only expose the trailer (UNPROTECTED + "TR" hash)
        # while the full DRM version lives in "purchasable".
        purchasable = playset.get("purchasable", [])
        if purchasable and all(str(a.get("drmType", "")) == "UNPROTECTED" for a in available):
            console.print(
                f"[yellow]TIMvision: '{content_id}' has no active right "
                "(only the trailer is available — purchase required)"
            )
            return None

        stream = self._pick_best_stream(available)
        if not stream:
            logger.error(f"TIMvision: no stream available for {content_id} (purchase required?)")
            return None

        # Check for trailer (short duration) - TVOD content often only has trailer in available
        stream_duration = stream.get("duration", 0)
        if stream_duration and stream_duration < 300:  # Less than 5 minutes = trailer
            console.print(
                f"[yellow]TIMvision: '{content_id}' appears to be a trailer ({stream_duration}s) "
                "- full content requires purchase (TVOD)"
            )
            return None

        try:
            resp = self._session.put(
                f"{TIMVISION_HAPI}/conso/view",
                params={"include": "medias"},
                json=stream,
                headers=headers,
                timeout=30,
            )
            if resp.status_code != 200:
                logger.error(f"TIMvision view failed: {resp.status_code} - {resp.text[:200]}")
                return None
            view = resp.json()
        except Exception as e:
            logger.error(f"TIMvision view error: {e}")
            return None

        mpd_url = ""
        license_path = ""
        drm_id = ""
        for media in view.get("medias", []):
            drm_id = media.get("drmId") or drm_id
            license_path = media.get("@licence") or license_path
            for file_data in media.get("files", []):
                if file_data.get("mimeType") == "application/dash+xml" and file_data.get("distribURL"):
                    mpd_url = file_data["distribURL"]
        if not mpd_url:
            logger.error(f"TIMvision: no DASH manifest for {content_id}")
            return None

        info = {
            "mpd_url": mpd_url,
            "drm_id": drm_id,
            "quality": stream.get("quality", ""),
            "drm_type": stream.get("drmType", ""),
        }
        if license_path:
            license_url = f"{TIMVISION_HAPI}{license_path}" if license_path.startswith("/") else license_path
            info["license_url"] = license_url
            
            # Determine DRM type from stream info
            drm_type = stream.get("drmType", "")
            if "PLAYREADY" in drm_type:
                # For PlayReady, use custom SOAP envelope expected by Canal+ MDRM
                info["license_request_fn"] = self._make_playready_license_request_fn(license_url, drm_id)
                info["license_headers"] = {
                    "Content-Type": "text/plain",
                    **self._hapi_headers(self.get_pass_token()),
                }
            else:
                # Widevine: use custom license request (base64 challenge)
                info["license_request_fn"] = self._make_license_request_fn(license_url, drm_id)
                info["license_headers"] = {"Content-Type": "text/plain", **self._hapi_headers(self.get_pass_token())}
                info["license_data"] = {"drmConfig": "mkpl::true", "drmId": drm_id}
        
        return info

    def _make_playready_license_request_fn(self, license_url: str, drm_id: str):
        """Create PlayReady license request function for Canal+ MDRM.
        
        The challenge from pyplayready is already a SOAP envelope (WRM header).
        We send it directly with Content-Type: text/plain.
        Returns the SOAP envelope part of the license response as raw XML string.
        """
        def license_request_fn(challenge: bytes, item: dict) -> str:
            # Challenge is already a SOAP envelope from pyplayready
            challenge_str = challenge.decode('utf-8') if isinstance(challenge, bytes) else challenge
            soap_start = challenge_str.find("<soap:Envelope")
            if soap_start >= 0:
                challenge_str = challenge_str[soap_start:]
            
            resp = self._session.post(
                license_url,
                params={"drmConfig": "mkpl::true", "drmId": drm_id},
                data=challenge_str.encode('utf-8'),
                headers={
                    "Content-Type": "text/plain",
                    **self._hapi_headers(self.get_pass_token()),
                },
                timeout=60,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"TIMvision PlayReady license failed: {resp.status_code} - {resp.text[:500]}")
            
            # Extract just the SOAP envelope from the licenseresponse wrapper
            # Response format: <licenseresponse ...><clientresponse ...><soap:Envelope>...</soap:Envelope></clientresponse></licenseresponse>
            soap_start = resp.text.find("<soap:Envelope")
            soap_end = resp.text.rfind("</soap:Envelope>")
            if soap_start >= 0 and soap_end >= 0:
                soap_envelope = resp.text[soap_start:soap_end + 16]  # +16 for '</soap:Envelope>'
                # Add XML declaration
                full_response = '<?xml version="1.0" encoding="utf-8"?>' + soap_envelope
            else:
                # Fallback: use full response
                full_response = resp.text
            
            # Return raw XML string (not base64) - CDM will encode as UTF-8
            return full_response
        
        return license_request_fn

    def _make_license_request_fn(self, license_url: str, drm_id: str):
        def license_request_fn(challenge: bytes, item: dict) -> str:
            resp = self._session.post(
                license_url,
                data=base64.b64encode(challenge),
                params={"drmConfig": "mkpl::true", "drmId": drm_id},
                headers={"Content-Type": "text/plain", **self._hapi_headers(self.get_pass_token())},
                timeout=60,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"TIMvision license failed: {resp.status_code} - {resp.text[:200]}")
            # Response is a SOAP envelope, extract base64 license from it
            match = re.search(r"<license(?:\s[^>]*)?>(.*?)</license>", resp.text, re.S)
            if not match:
                raise RuntimeError(f"TIMvision license response missing <license>: {resp.text[:200]}")
            # Return base64 string (not decoded) - CDM will decode it
            return match.group(1).strip()

        return license_request_fn

    def get_stream_url(self, content_id: str, content_type: str = "movie") -> str | None:
        """Get DASH MPD URL for content (hapi playset/view)."""
        info = self.get_playback_info(content_id)
        return info.get("mpd_url") if info else None

    def _playset(self, content_id: str) -> dict | None:
        """Fetch and cache the Hapi playset (rights/availability) for a playable content unit."""
        if not content_id:
            return None
        if content_id in self._playset_cache:
            return self._playset_cache[content_id]
        pass_token = self.get_pass_token()
        if not pass_token:
            return None
        try:
            resp = self._session.get(
                f"{TIMVISION_HAPI}/conso/playset/unit/{content_id}",
                headers=self._hapi_headers(pass_token),
                timeout=30,
            )
            playset = resp.json() if resp.status_code == 200 else None
        except Exception as e:
            logger.debug(f"TIMvision playset error for {content_id}: {e}")
            playset = None
        self._playset_cache[content_id] = playset
        return playset

    @staticmethod
    def _playset_status(playset: dict | None) -> str:
        """Classify a playset: included, external, purchase, trailer, unavailable (or '' if no payload)."""
        if not isinstance(playset, dict):
            return ""
        available = [a for a in (playset.get("available") or []) if isinstance(a, dict)]
        purchasable = playset.get("purchasable") or []

        def drm(entry):
            return str(entry.get("drmType") or "").upper()

        def tech(entry):
            return str(entry.get("distTechnology") or "").upper()

        def func(entry):
            return str(entry.get("functionalType") or "").upper()

        def is_deeplink(entry):
            return drm(entry) == "DEEPLINK" or tech(entry) == "DEEPLINK"

        def is_trailer(entry):
            return func(entry) == "TEASER"

        playable = [a for a in available if not is_deeplink(a) and not is_trailer(a)]
        if playable:
            return "included"
        if any(is_deeplink(a) for a in available):
            return "external"
        if purchasable:
            return "purchase"
        if available:
            return "trailer"
        return "unavailable"

    def _first_episode_id(self, brand_id: str) -> str:
        """First playable episode content id of a series/folder brand (cached)."""
        if brand_id in self._first_episode_cache:
            return self._first_episode_cache[brand_id]
        try:
            episodes = self.get_episodes(brand_id)
        except Exception as e:
            logger.debug(f"TIMvision first episode lookup failed for {brand_id}: {e}")
            episodes = []
        episodes = [ep for ep in episodes if ep.get("id")]
        episodes.sort(key=lambda ep: (ep.get("season") or 0, ep.get("episode") or 0))
        first = episodes[0]["id"] if episodes else ""
        self._first_episode_cache[brand_id] = first
        return first

    def _search_item_playset(self, search_item: dict) -> dict | None:
        content_id = str(search_item.get("contentID") or search_item.get("contentId") or search_item.get("id") or "").strip()
        if not content_id:
            return None
        item_type = str(search_item.get("type") or "").lower()
        if item_type in ("folder", "series", "brand", "show", "season"):
            first_episode = self._first_episode_id(content_id)
            return self._playset(first_episode) if first_episode else None
        return self._playset(content_id)

    def get_availability_type(self, content_id: str) -> str:
        """
        Determine if content is SVOD (included in subscription) or TVOD (pay-per-view).
        Returns: "SVOD", "TVOD", "EXTERNAL", "UNAVAILABLE", or "UNKNOWN"
        """
        if not content_id:
            return "UNKNOWN"
        status = self._playset_status(self._playset(content_id))
        if status == "included":
            return "SVOD"
        if status == "purchase":
            return "TVOD"
        if status == "external":
            return "EXTERNAL"
        if status in ("trailer", "unavailable"):
            return "UNAVAILABLE"
        return "UNKNOWN"

    def get_availability_label(self, search_item: dict, use_playset: bool = True) -> str:
        """
        Get detailed availability label from a search result item (Hapi playset rights when available):
        'Included (Discovery+)', 'Purchase/Rental (TIMvision)', 'External (Prime Video)', etc.
        """
        item_type = str(search_item.get("type") or "").lower()
        if item_type == "personality":
            return "Person"

        is_tvod = bool(search_item.get("isTVoD", False))
        is_in_offer = bool(search_item.get("isInOffer", False))
        alt_logo = search_item.get("altLogoChannel", "") or ""
        stickers = search_item.get("stickers") or []
        sticker_labels = {str(s.get("label") or "").strip().lower() for s in stickers if isinstance(s, dict)}
        has_acquista = bool(sticker_labels & {"acquista", "noleggia", "rent", "buy"})

        def normalize_partner(logo: str) -> str:
            logo_upper = logo.upper()
            if "TIMVISION" in logo_upper:
                return "TIMvision"
            if "DISCOVERY" in logo_upper:
                return "Discovery+"
            if "MEDIASET" in logo_upper:
                return "Mediaset"
            if "PARAMOUNT" in logo_upper:
                return "Paramount+"
            if "KIDS" in logo_upper:
                return "TIMvision Kids"
            if "LA7" in logo_upper:
                return "La7"
            return logo

        partner = normalize_partner(alt_logo)

        if use_playset:
            status = self._playset_status(self._search_item_playset(search_item))
            if status == "included":
                return f"Included ({partner})" if partner else "Included"
            if status == "external":
                return f"External ({partner})" if partner else "External"
            if status == "purchase":
                return f"Purchase/Rental ({partner})" if partner else "Purchase/Rental"
            if status == "trailer":
                return f"Trailer only ({partner})" if partner else "Trailer only"
            if status == "unavailable":
                return f"Unavailable ({partner})" if partner else "Unavailable"

        logo_upper = alt_logo.upper()
        external_logos = ("PRIME", "DISNEY", "HBO", "NETFLIX", "APPLE")
        included_logos = ("TIMVISION", "MEDIASET", "DISCOVERY", "KIDS", "PARAMOUNT", "LA7")
        if is_tvod or has_acquista or "TVOD" in logo_upper:
            return f"Purchase/Rental ({partner})" if partner else "Purchase/Rental"
        if any(keyword in logo_upper for keyword in external_logos):
            return f"External ({partner})" if partner else "External"
        if any(keyword in logo_upper for keyword in included_logos) or is_in_offer:
            return f"Included ({partner})" if partner else "Included"
        return "Unknown"

    # ------------------------------------------------------------------
    # Episodes (series)
    # ------------------------------------------------------------------
    def get_episodes(self, brand_id: str, season_id: str | None = None) -> list[dict]:
        """Get all episodes of a series brand ID with season/episode numbers.
        
        Args:
            brand_id: The brand/series ID
            season_id: Optional season ID to fetch episodes for a specific season
        """
        if not self.token:
            self._authenticate()
        if not self.token:
            return []
        try:
            params = {}
            if season_id:
                params["seasonID"] = season_id
            resp = self._session.get(
                f"{TIMVISION_HODOR_API}/episodes/{self.token}/{brand_id}",
                params=params,
                headers={"xx-operator": "pc", "xx-service": "mycanal", "xx-available-display-languages": "it-IT"},
                timeout=30,
            )
            if resp.status_code != 200:
                logger.warning(f"TIMvision episodes failed: {resp.status_code}")
                return []
            
            episodes = resp.json().get("episodes", {}).get("contents", [])
            processed = []
            for ep in episodes:
                ep_id = ep.get("contentID") or ep.get("id", "")
                if not ep_id:
                    continue
                processed.append({
                    "id": ep_id,
                    "name": ep.get("editorialTitle") or ep.get("title", ""),
                    "season": ep.get("seasonNumber"),
                    "episode": ep.get("episodeNumber"),
                    "image": ep.get("URLImage", ""),
                })
            return processed
        except Exception as e:
            logger.error(f"TIMvision episodes error: {e}")
            return []

    def search(self, query: str, page: int = 0) -> list:
        """Search TIMvision content using the web app's Hodor search endpoint."""
        if not self.is_authenticated():
            if not self.login():
                return []

        # Ensure we have a token
        if not self.token:
            self._authenticate()
        if not self.token:
            logger.error("TIMvision: no token available for search")
            return []

        try:
            params = {
                "distmodes": json.dumps(["catchup", "svod", "tvod"], separators=(",", ":")),
                "imageRatio": "169",
                "displayNBOLogo": "true",
                "displayLogo": "true",
                "trkBOLayout": "[Web/And TV/And mob] Search with TVOD",
            }
            if page:
                params.update({"page": page + 1, "pageSize": 20})
            search_url = (
                f"{TIMVISION_HODOR_API}/search/timvision_partner_discover/"
                f"{self.token}/query/{quote(query, safe='')}"
            )
            resp = self._session.get(
                search_url,
                params=params,
                headers={
                    "xx-available-display-languages": "it-IT",
                    "xx-operator": "pc",
                    "xx-service": "mycanal",
                },
                timeout=30,
            )
            if resp.status_code != 200:
                logger.warning(f"TIMvision search failed: {resp.status_code} - {resp.text[:200]}")
                return []
            data = resp.json()
            if isinstance(data, dict):
                results = data.get("contents", [])
                if isinstance(results, list):
                    return results
            logger.warning("TIMvision search returned an unexpected response structure")
            return []
        except Exception as e:
            logger.error(f"TIMvision search error: {e}")
            return []

    def get_content(self, content_id: str) -> dict | None:
        """Get content metadata by ID using hodor API."""
        if not self.is_authenticated():
            if not self.login():
                return None

        if not self.token:
            self._authenticate()
        if not self.token:
            return None

        try:
            resp = self._session.get(
                f"{TIMVISION_HODOR_API}/page/{self.token}/{content_id}.json",
                params={"aegon": "true"},
                timeout=30,
            )
            if resp.status_code != 200:
                logger.warning(f"TIMvision content failed: {resp.status_code}")
                return None
            return resp.json()
        except Exception as e:
            logger.error(f"TIMvision content error: {e}")
            return None
