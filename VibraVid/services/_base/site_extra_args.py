# 15.09.26

import argparse
import inspect
import json
import logging
import shlex
from contextlib import contextmanager

from rich.console import Console

from VibraVid.core.ui.tracker import context_tracker
from VibraVid.utils import config_manager, disk_cache

from .site_loader import load_search_functions, service_meta

console = Console()
logger = logging.getLogger(__name__)
_LOGIN_NON_CREDENTIAL_KEYS = {"cdm", "args", "country", "region", "locale", "profile", "process"}
_PROCESS_SWITCHES = ("live_mux", "live_decrypt", "rebase_tfdt")
_SHARED_SITE_DESTS = ("extra_video",)  # the options every service takes in its login.toml args (_register_shared_site_args)


class SiteLoginError(Exception):
    """``--login`` cannot run for this service: it has no such login, or not with its current options."""


def _register_shared_site_args(parser: argparse.ArgumentParser) -> list[str]:
    """The options every service takes in its login.toml ``args``, beside its own ``register_cli_args``: they apply to every download of that service."""
    if "--extra-video" in parser._option_string_actions:
        return []
    parser.add_argument("--extra-video", dest="extra_video", default=None, metavar="QUALITIES", help='Also save every download of this service at these qualities, one file each with the same audio and subtitles (e.g. "1080p" or "1080p,720p")')
    return ["extra_video"]


def _site_args_parser(site: str) -> tuple[argparse.ArgumentParser, list[str]]:
    """A parser of the options *site* takes in its login.toml ``args``: its own ``register_cli_args`` ones, then the shared ones."""
    lazy = load_search_functions().get(f"{site}_search")
    module = lazy.get_module() if lazy else None
    register = getattr(module, "register_cli_args", None) if module else None
    mini_parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    dests = list(register(mini_parser) or []) if callable(register) else []
    dests += _register_shared_site_args(mini_parser)
    return mini_parser, dests


def parse_site_extra_args(site: str, raw: str) -> dict:
    """
    Parse a free-text CLI-style string  using the target site's own register_cli_args(parser), the same argparse definitions the CLI already uses, plus the shared options (``--extra-video``).
    """
    if not raw or not raw.strip():
        return {}

    mini_parser, dests = _site_args_parser(site)

    try:
        tokens = shlex.split(raw)
        parsed, _unknown = mini_parser.parse_known_args(tokens)
    except (SystemExit, argparse.ArgumentError, ValueError) as e:
        raise ValueError(f"Invalid custom option for '{site}': {e}") from e

    # dests such as season/episode are registered by the main parser, not by the mini parser
    # A shared option is there only when written, so a service sees the same options as before
    return {
        dest: getattr(parsed, dest)
        for dest in dests
        if hasattr(parsed, dest) and not (dest in _SHARED_SITE_DESTS and getattr(parsed, dest) is None)
    }


def get_site_extra_args_schema(site: str) -> list[dict]:
    """
    Introspect the target site's register_cli_args(parser), plus the shared options every service takes (``--extra-video``)
    """
    if load_search_functions().get(f"{site}_search") is None:
        return []

    mini_parser, _ = _site_args_parser(site)
    args = []
    for action in mini_parser._actions:
        flags = [f for f in action.option_strings if f.startswith("--")] or list(action.option_strings)
        if not flags:
            continue

        if action.choices:
            kind = "choice"
        elif action.nargs == 0:
            kind = "flag"
        elif action.type is int:
            kind = "int"
        else:
            kind = "text"

        args.append({
            "flag": flags[0],
            "dest": action.dest,
            "kind": kind,
            "choices": [c for c in action.choices] if action.choices else [],
            "default": action.default,
            "help": action.help or "",
        })

    return args


def _filled(value) -> bool:
    return value is not None and str(value).strip() != ""


def get_site_interactive_login(site: str):
    """The site's ``interactive_login()`` hook (log in / pair the device now, asking what it needs), or ``None``."""
    lazy = load_search_functions().get(f"{site}_search")
    module = lazy.get_module() if lazy else None
    hook = getattr(module, "interactive_login", None) if module else None
    return hook if callable(hook) else None


def interactive_login_available(site: str, options: dict | None = None) -> bool:
    """The site's ``interactive_login()`` hook is usable with *options* (default: its ``args`` in login.toml), e.g. only some --country have one."""
    lazy = load_search_functions().get(f"{site}_search")
    module = lazy.get_module() if lazy else None
    check = getattr(module, "interactive_login_available", None) if module else None
    return bool(check(resolve_persisted_site_options(site) if options is None else options)) if callable(check) else True


def site_can_pair(site: str) -> bool:
    """'Log in / pair device' makes sense for this site: it has ``interactive_login()`` and it is usable right now."""
    return get_site_interactive_login(site) is not None and interactive_login_available(site)


def _site_label(site: str) -> str:
    return service_meta(site).get("label") or site


def run_site_login(site: str, kind: str | None = None) -> bool:
    """``--login``: the site's ``interactive_login()`` now, as 'Log in / pair device' in the GUI/TUI; *kind* picks one of several logins (amazon_music: tv, phone)."""
    hook = get_site_interactive_login(site)
    options = {**resolve_persisted_site_options(site), **(context_tracker.site_options or {})}
    if hook is None:
        raise SiteLoginError(f"{_site_label(site)} has no device pairing or interactive login: its credentials go in the [{site}] section of {config_manager.login_file_path}")
    if not interactive_login_available(site, options):
        raise SiteLoginError(f"{_site_label(site)} has no interactive login with these options (e.g. --country)")
    if not kind:
        return hook() is not False

    try:
        takes_kind = bool(inspect.signature(hook).parameters)
    except (TypeError, ValueError):  # compiled hook without a readable signature: let it answer
        takes_kind = True
    if not takes_kind:
        raise SiteLoginError(f"{_site_label(site)} has a single login: use --login without '{kind}'")
    return hook(kind) is not False


def get_site_session_info(site: str) -> dict:
    """Return cached/interactive session state for *site*: active login kind and whether logout is available."""
    lazy = load_search_functions().get(f"{site}_search")
    module = lazy.get_module() if lazy else None
    active = disk_cache.get_active_login(site)
    has_kind_hook = False
    if not active and module is not None:
        hook = getattr(module, "active_login_kind", None)
        if callable(hook):
            has_kind_hook = True
            try:
                val = hook()
                active = str(val).strip().lower() or None if val else None
            except Exception:
                logger.debug(f"active_login_kind failed for {site}", exc_info=True)
    if active:
        has_session = True
    elif has_kind_hook:
        has_session = False
    else:
        supports_interactive = module is not None and (
            callable(getattr(module, "interactive_login", None)) or callable(getattr(module, "logout", None))
        )
        has_session = supports_interactive and disk_cache.has_service_files(site)
    return {
        "active_login": active,
        "has_session": has_session,
        "can_logout": has_session,
    }


def run_site_logout(site: str) -> bool:
    """``--logout``: the site's ``logout()`` hook, else its saved sessions (cached files); credentials typed in login.toml stay."""
    lazy = load_search_functions().get(f"{site}_search")
    module = lazy.get_module() if lazy else None
    hook = getattr(module, "logout", None) if module else None
    if callable(hook):
        ok = hook() is not False
        if ok:
            disk_cache.set_active_login(site, None)
        return ok

    removed = disk_cache.clear_service(site)
    console.print(f"[cyan][+][/cyan] [white]{_site_label(site)}: removed {removed} saved session file(s)[/white]")
    return True


def get_site_login_status(site: str) -> dict | None:
    """Determine whether this site has a login section or active cached session, and if so whether its required keys are present."""
    lazy = load_search_functions().get(f"{site}_search")
    module = lazy.get_module() if lazy else None
    spec = getattr(module, "LOGIN", None) if module else None
    session = get_site_session_info(site)
    active_login = session.get("active_login")

    if isinstance(spec, dict):
        status = _login_status_from_spec(site, spec)
        if active_login:
            status["present"] = True
            status["missing"] = []
            status["active_login"] = active_login
        return status

    if not config_manager.login.has_section(site):
        if active_login:
            need = "optional" if service_meta(site).get("login") == "optional" else "required"
            return {"need": need, "present": True, "missing": [], "keys": [], "active_login": active_login}
        return None
    values = config_manager.login.get_section(site)

    credentials = {k: v for k, v in values.items() if str(k).strip().lower() not in _LOGIN_NON_CREDENTIAL_KEYS}
    if values and not credentials:
        if active_login:
            need = "optional" if service_meta(site).get("login") == "optional" else "required"
            return {"need": need, "present": True, "missing": [], "keys": [], "active_login": active_login}
        return None  # only options (args, cdm, ...): the service has no login
    keys = [{"key": str(k).strip(), "present": _filled(v), "optional": False} for k, v in credentials.items()]
    present = bool(active_login) or any(k["present"] for k in keys)
    result = {
        "need": "optional" if service_meta(site).get("login") == "optional" else "required",
        "present": present,
        "missing": [] if present else [k["key"] for k in keys],
        "keys": keys,
    }
    if active_login:
        result["active_login"] = active_login
    return result


def _login_status_from_spec(site: str, spec: dict) -> dict:
    section = spec.get("section") or site

    def has(key: str) -> bool:
        return _filled(config_manager.login.get(section, key, default=None))

    keys = [{"key": k, "present": has(k), "optional": False} for k in spec.get("keys") or []]
    any_of = [{"key": k, "present": has(k), "optional": False} for k in spec.get("any_of") or []]
    optional = [{"key": k, "present": has(k), "optional": True} for k in spec.get("optional_keys") or []]

    satisfied = all(k["present"] for k in keys) and (not any_of or any(k["present"] for k in any_of))
    missing = [k["key"] for k in keys if not k["present"]]
    if any_of and not any(k["present"] for k in any_of):
        missing.append(" or ".join(k["key"] for k in any_of))

    return {
        "need": "optional" if spec.get("need") == "optional" else "required",
        "present": satisfied,
        "missing": missing,
        "keys": keys + any_of + optional,
    }


def resolve_persisted_site_options(site: str) -> dict:
    """
    Look up the `args` of this site in login.toml and parse them like command-line options, so every download of that site picks them up without any per-download input.
    """
    if not site:
        return {}

    section = config_manager.login.get_section(site) or config_manager.login.get_section(site.lower())
    raw = (section or {}).get("args", "")
    if not raw:
        return {}

    try:
        return parse_site_extra_args(site, raw)
    except ValueError:
        logger.warning(f"Invalid 'args' in login.toml for site '{site}': {raw!r}")
        return {}


def _as_switch(site: str, name: str, value) -> bool | None:
    """A `process` switch as bool (true/false, "true"/"false", 1/0); anything else is ignored with a warning."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, str)) and str(value).strip().lower() in ("true", "1", "false", "0"):
        return str(value).strip().lower() in ("true", "1")
    logger.warning(f"Invalid 'process.{name}' in login.toml for site '{site}': {value!r} (expected true or false)")
    return None


def resolve_site_process(site: str) -> dict[str, bool | None]:
    """Resolve the `process` switches of this site in login.toml, returning a dict of {switch_name: bool | None}."""
    result: dict[str, bool | None] = dict.fromkeys(_PROCESS_SWITCHES)
    if not site:
        return result

    try:
        section = config_manager.login.get_section(site) or config_manager.login.get_section(site.lower())
        raw = (section or {}).get("process")
        if isinstance(raw, str):
            raw = json.loads(raw) if raw.strip() else None
    except Exception:
        logger.warning(f"Invalid 'process' in login.toml for site '{site}'", exc_info=True)
        return result

    if raw is None:
        return result
    
    if not isinstance(raw, dict):
        logger.warning(f"Invalid 'process' in login.toml for site '{site}': {raw!r} (expected a table)")
        return result

    for name, value in raw.items():
        if name not in _PROCESS_SWITCHES:
            logger.warning(f"Unknown 'process.{name}' in login.toml for site '{site}' (known: {', '.join(_PROCESS_SWITCHES)})")
            continue
        result[name] = _as_switch(site, name, value)
    return result


@contextmanager
def persisted_site_options(site: str):
    """For GUI / TUI calls (search, seasons, download): the `args` of *site* in login.toml are the site options while the block runs, then the previous ones are restored."""
    from VibraVid.core.ui.tracker import context_tracker

    previous = context_tracker.site_options
    context_tracker.site_options = resolve_persisted_site_options(site)
    try:
        yield
    finally:
        context_tracker.site_options = previous
