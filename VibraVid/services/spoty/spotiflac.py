import contextlib
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import IO, Any

from rich.console import Console

from VibraVid.core.muxing.helper.audio import process_song
from VibraVid.core.ui.bar_manager import DownloadBarManager
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.provider.musiclyric import get_lyrics
from VibraVid.services._base.tv_display_manager import map_song_path
from VibraVid.setup import get_ffmpeg_path, get_ffprobe_path
from VibraVid.utils.logger import LOG_LEVEL

logger = logging.getLogger(__name__)
console = Console()


def _apply_spotiflac_log_level(level: int) -> None:
    """Force the level on SpotiFLAC's and browser/HTTP library loggers so DEBUG noise
    obeys config, and keep their records off the terminal.

    SpotiFLAC installs its own ``StreamHandler`` when imported, so lowering the logger
    level alone still prints WARNING/ERROR lines to the console. Here the non-file
    handlers are removed and ``propagate`` is enabled so records reach VibraVid's file
    handler only.
    """
    prefixes = ("SpotiFLAC", "pydoll", "websockets", "httpcore", "hpack", "httpx")
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if not hasattr(obj, "setLevel"):
            continue
        if name == "SpotiFLAC" or name.startswith(prefixes):
            lg = logging.getLogger(name)
            lg.setLevel(level)
            lg.propagate = True
            for handler in list(lg.handlers):
                if not isinstance(handler, logging.FileHandler):
                    lg.removeHandler(handler)


_PROVIDER_CHAIN = [
    "ext:tidal-web",
    "ext:qobuz-web",
    "ext:amazon",
    "ext:deezer",
]


_PYDOLL_PREFERENCES_PATCHED = False


def _patch_pydoll_preferences() -> None:
    """Create an empty Preferences file so pydoll can back it up and close cleanly."""
    global _PYDOLL_PREFERENCES_PATCHED
    if _PYDOLL_PREFERENCES_PATCHED:
        return
    _PYDOLL_PREFERENCES_PATCHED = True
    try:
        from pydoll.browser.chromium import base as _pydoll_base

        _original = _pydoll_base.Browser._set_browser_preferences_in_user_data_dir

        def _patched(self, user_data_dir):
            default_dir = os.path.join(user_data_dir, "Default")
            os.makedirs(default_dir, exist_ok=True)
            prefs = os.path.join(default_dir, "Preferences")
            if not os.path.exists(prefs):
                with open(prefs, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            return _original(self, user_data_dir)

        _pydoll_base.Browser._set_browser_preferences_in_user_data_dir = _patched
    except Exception:
        logger.debug("[spotiflac] could not patch pydoll preferences handling")


_EXTENSION_GUARD_PATCHED = False
_VERSION_PATTERN = re.compile(r"(\d+(?:\.\d+)*)")

_DEFAULT_SPOTIFLAC_REGISTRIES = "https://raw.githubusercontent.com/mornyeapp/Mornye-Extension/main/registry.json"


def _bundled_extensions_dir() -> Path | None:
    """Provider extensions bundled next to this module (legacy docker path fallback)."""
    package_dir = Path(__file__).resolve().parent
    candidates = [package_dir / "extensions"]
    with contextlib.suppress(Exception):
        candidates.append(Path(__file__).resolve().parents[3] / "docker/spotiflac/extensions")
    return next((candidate for candidate in candidates if candidate.is_dir()), None)


def _extension_manifest(directory: Path) -> dict:
    """Parsed manifest.json of an extension directory, or an empty dict."""
    try:
        import json

        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        return manifest if isinstance(manifest, dict) else {}
    except Exception:
        return {}


def _extension_version(directory: Path) -> str:
    """Version declared in an extension's manifest, or an empty string."""
    return str(_extension_manifest(directory).get("version") or "")


def _extension_compatible(manifest: dict, current: tuple[int, ...]) -> bool:
    """Whether an extension manifest can run on the installed SpotiFLAC.

    Guards the bundled copy overrides: an extension that requires a newer app
    version or the ``deferredPreview@1`` runtime feature (absent in 5.0.6) is
    never installed over a working one.
    """
    if not manifest:
        return False
    required = _version_tuple(manifest.get("minAppVersion") or "")
    if current > (0,) and required > current:
        return False
    features = manifest.get("requiredRuntimeFeatures") or []
    if isinstance(features, list) and any(str(feature).startswith("deferredPreview@") for feature in features):
        return False
    return True


def _install_bundled_extensions() -> int:
    """Copy missing or older bundled extensions into SpotiFLAC's dir, checking compatibility."""
    source = _bundled_extensions_dir()
    if source is None:
        return 0
    try:
        from SpotiFLAC.extensions.manager import DEFAULT_EXT_DIR
    except Exception:
        logger.debug("[spotiflac] SpotiFLAC extensions path unavailable")
        return 0

    target = Path(DEFAULT_EXT_DIR)
    current = _version_tuple(_spotiflac_version())
    changed = 0
    try:
        target.mkdir(parents=True, exist_ok=True)
        for entry in sorted(source.iterdir()):
            if not entry.is_dir() or not (entry / "manifest.json").is_file():
                continue
            destination = target / entry.name
            bundled_manifest = _extension_manifest(entry)
            bundled_ok = _extension_compatible(bundled_manifest, current)
            bundled_ver = _version_tuple(str(bundled_manifest.get("version") or ""))
            if destination.exists():
                installed_manifest = _extension_manifest(destination)
                installed_ok = _extension_compatible(installed_manifest, current)
                if not bundled_ok:
                    if not installed_ok:
                        logger.warning(
                            f"[spotiflac] estensione inclusa {entry.name} non compatibile con SpotiFLAC {_spotiflac_version() or '?'}: lasciata invariata"
                        )
                    continue
                installed_ver = _version_tuple(str(installed_manifest.get("version") or ""))
                if installed_ok and bundled_ver and bundled_ver <= installed_ver:
                    continue
                # Stage outside the extensions directory so SpotiFLAC never sees
                # a partial copy as a provider.
                staging = Path(tempfile.mkdtemp(prefix=".ext-staging-", dir=str(target.parent)))
                staged = staging / entry.name
                backup = staging / (entry.name + ".old")
                try:
                    shutil.copytree(entry, staged)
                    os.replace(destination, backup)
                    try:
                        os.replace(staged, destination)
                    except Exception:
                        os.replace(backup, destination)
                        raise
                except Exception:
                    logger.debug(
                        f"[spotiflac] bundled extension upgrade failed for {entry.name}", exc_info=True
                    )
                    continue
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
                changed += 1
            else:
                if not bundled_ok:
                    logger.warning(
                        f"[spotiflac] estensione inclusa {entry.name} non compatibile con SpotiFLAC {_spotiflac_version() or '?'}: non installata"
                    )
                    continue
                shutil.copytree(entry, destination)
                changed += 1
    except Exception:
        logger.debug("[spotiflac] bundled extension copy failed", exc_info=True)
        return changed
    if changed:
        logger.info(f"[spotiflac] estensioni incluse installate/aggiornate: {changed}")
    return changed


def _ensure_extension_registry() -> None:
    """Use the default registry only when no bundled extensions exist and none is configured."""
    if str(os.environ.get("SPOTIFLAC_REGISTRIES") or "").strip():
        return
    if _bundled_extensions_dir() is not None:
        return
    os.environ["SPOTIFLAC_REGISTRIES"] = _DEFAULT_SPOTIFLAC_REGISTRIES


def _version_tuple(value: Any) -> tuple[int, ...]:
    """Numeric tuple from a version string, ignoring suffixes like ``-beta``."""
    match = _VERSION_PATTERN.search(str(value or ""))
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def _spotiflac_version() -> str:
    try:
        import SpotiFLAC

        version = str(getattr(SpotiFLAC, "__version__", "") or "")
        if version:
            return version
    except Exception:
        pass
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("SpotiFLAC")
    except Exception:
        return ""


def _allowed_incompatible_extensions() -> set[str]:
    """Extension ids allowed despite requiring a newer SpotiFLAC (env allow-list)."""
    raw = os.environ.get("SPOTIFLAC_ALLOW_NEWER_EXTENSIONS")
    if raw is None:
        return set()
    return {part.strip() for part in raw.split(",") if part.strip()}


def _patch_extension_compat_guard() -> None:
    """Drop registry extensions that require a newer SpotiFLAC than the installed one."""
    global _EXTENSION_GUARD_PATCHED
    if _EXTENSION_GUARD_PATCHED:
        return
    try:
        from SpotiFLAC.extensions import manager as _manager
    except Exception:
        logger.debug("[spotiflac] extension manager unavailable: version guard skipped")
        return
    current = _version_tuple(_spotiflac_version())
    if current <= (0,):
        logger.debug("[spotiflac] SpotiFLAC version unknown: extension guard skipped")
        return

    _allowed = _allowed_incompatible_extensions()
    _original = _manager.ExtensionManager.fetch_registry

    def _guarded(self, url=None):
        entries = _original(self, url)
        kept, skipped, allowed = [], [], []
        for entry in entries or []:
            required = _version_tuple(getattr(entry, "min_app_version", "") or "")
            entry_id = str(getattr(entry, "id", "") or "")
            if required > current:
                label = f"{entry_id or '?'} {getattr(entry, 'version', '?')} (richiede {entry.min_app_version})"
                if entry_id in _allowed:
                    allowed.append(label)
                    kept.append(entry)
                    continue
                skipped.append(label)
                continue
            kept.append(entry)
        if allowed:
            logger.warning(
                f"[spotiflac] estensioni oltre la versione richiesta installate comunque (allow-list): {', '.join(allowed)}"
            )
        if skipped:
            logger.info(f"[spotiflac] estensioni non compatibili saltate: {', '.join(skipped)}")
        return kept

    _manager.ExtensionManager.fetch_registry = _guarded
    _EXTENSION_GUARD_PATCHED = True


_EXTENSION_RMTREE_PATCHED = False


def _patch_extension_rmtree_race() -> None:
    """Ignore FileNotFoundError when concurrent updates race on rmtree."""
    global _EXTENSION_RMTREE_PATCHED
    if _EXTENSION_RMTREE_PATCHED:
        return
    try:
        import shutil as _shutil

        from SpotiFLAC.extensions import manager as _manager
    except Exception:
        logger.debug("[spotiflac] extension manager unavailable: rmtree guard skipped")
        return

    class _TolerantShutil:
        def __getattr__(self, name):
            return getattr(_shutil, name)

        def rmtree(self, path, *args, **kwargs):
            try:
                return _shutil.rmtree(path, *args, **kwargs)
            except FileNotFoundError:
                return None

    _manager.shutil = _TolerantShutil()
    _EXTENSION_RMTREE_PATCHED = True


_TURNSTILE_SOLVER_PATCHED = False
_TURNSTILE_LOCAL_HOSTS = ("127.0.0.1", "localhost")


def _detect_local_turnstile_solver() -> str:
    """Return a reachable local Turnstile bypasser URL, if one is running."""
    try:
        import httpx
    except Exception:
        return ""
    port = (os.environ.get("TURNSTILE_SOLVER_PORT") or "8192").strip() or "8192"
    for host in _TURNSTILE_LOCAL_HOSTS:
        base = f"http://{host}:{port}"
        try:
            response = httpx.get(f"{base}/health", timeout=0.4)
        except Exception:
            continue
        try:
            alive = response.status_code == 200 and (response.json() or {}).get("status") == "ok"
        except Exception:
            alive = False
        if alive:
            return base
    return ""


def _build_solver_shim():
    """Stand-in for ``SpotiFLAC.core.solver`` when pydoll is not installed."""
    import sys
    import types

    _missing_message = (
        "This SpotiFLAC browser helper needs pydoll, which is not installed. "
        "The seleniumbase Turnstile solver does not use it."
    )

    def _needs_pydoll(*_args, **_kwargs):
        # solve/solve_with_callback and the other helpers are called as plain
        # functions; they must raise here, not return a context manager.
        raise RuntimeError(_missing_message)

    async def _needs_pydoll_async(*_args, **_kwargs):
        raise RuntimeError(_missing_message)

    class _Slot:
        async def __aenter__(self):
            raise RuntimeError(_missing_message)

        async def __aexit__(self, *_exc):
            return None

    module = types.ModuleType("SpotiFLAC.core.solver")
    module.solve_with_callback = _needs_pydoll
    module.solve = _needs_pydoll
    module.acquire_browser_slot = lambda: _Slot()
    module.build_chromium_options = _needs_pydoll
    module.isolate_browser_temp_dir = _needs_pydoll
    module._kill_by_profile_dir = lambda *_a, **_k: None
    module._cleanup_profile_dir = lambda *_a, **_k: None
    module._cleanup_pydoll_temp_dirs = lambda *_a, **_k: None
    module._ensure_xvfb = lambda *_a, **_k: None
    module._try_minimize_window = _needs_pydoll_async
    module.clear_solver_cache = lambda: None
    sys.modules["SpotiFLAC.core.solver"] = module

    # ``signed_session_mono`` imports pydoll directly at module top, before any
    # of the solver helpers. Register a minimal placeholder package so the mono
    # module still imports; the browser classes it references are never
    # instantiated because the seleniumbase solver replaces the whole flow.
    if "pydoll" not in sys.modules:
        try:
            import pydoll  # noqa: F401
        except Exception:
            _install_pydoll_stub(sys)
    return module


def _install_pydoll_stub(sys) -> None:
    """Register the smallest ``pydoll`` package that ``signed_session_mono`` needs."""
    import types

    class _Chrome:  # pragma: no cover - only referenced in annotations
        pass

    class _NetworkEvent:
        RESPONSE_RECEIVED = "Network.responseReceived"

    modules = {
        "pydoll": {},
        "pydoll.browser": {},
        "pydoll.browser.chromium": {"Chrome": _Chrome},
        "pydoll.protocol": {},
        "pydoll.protocol.network": {},
        "pydoll.protocol.network.events": {"NetworkEvent": _NetworkEvent},
    }
    for name, attrs in modules.items():
        stub = types.ModuleType(name)
        for attr, value in attrs.items():
            setattr(stub, attr, value)
        sys.modules.setdefault(name, stub)
    sys.modules["pydoll.browser.chromium"].Chrome = _Chrome
    sys.modules["pydoll.protocol.network.events"].NetworkEvent = _NetworkEvent


def _install_turnstile_solver() -> str:
    """Route ``solve_with_callback`` to remote bypasser, seleniumbase, or native pydoll."""
    global _TURNSTILE_SOLVER_PATCHED
    if _TURNSTILE_SOLVER_PATCHED:
        return "patched"

    try:
        from SpotiFLAC.core import solver as _solver
    except Exception:
        # pydoll missing: keep SpotiFLAC importable, then use seleniumbase.
        _solver = _build_solver_shim()

    # Accept the bypasser env name used by the stock VibraVid compose file
    # (BYPASSER_URL) as well as SpotiFLAC's TURNSTILE_SOLVER_URL.
    solver_url = (os.environ.get("TURNSTILE_SOLVER_URL") or os.environ.get("BYPASSER_URL") or "").rstrip("/")
    if not solver_url:
        solver_url = _detect_local_turnstile_solver()
    if solver_url:
        try:
            import httpx

            def _remote_solve_with_callback(
                sitekey: str = "",
                siteurl: str = "",
                timeout: int = 45,
                hold_open_seconds: float = 0.0,
                **_ignored,
            ):
                """Bypasser Docker/HTTP: invia URL al servizio e restituisce ``(token, grant)``.

                Stessa firma di ``SpotiFLAC.core.solver.solve_with_callback``: i caller
                passano ``(sitekey, challenge_url, timeout, hold_open_seconds)`` per posizione.
                """
                payload = {"url": siteurl, "sitekey": sitekey or "", "timeout": int(timeout or 45)}
                response = httpx.post(
                    f"{solver_url}/grant",
                    json=payload,
                    timeout=max(120, int(timeout or 45) + 90),
                )
                response.raise_for_status()
                data = response.json()
                grant = (data or {}).get("grant")
                if (data or {}).get("status") != "ok" or not grant:
                    raise RuntimeError(f"Turnstile solver did not return a grant: {data}")
                return (data.get("token") or ""), grant

            _solver.solve_with_callback = _remote_solve_with_callback
            _TURNSTILE_SOLVER_PATCHED = True
            logger.info(f"[spotiflac] Turnstile solver: bypasser at {solver_url}")
            return "remote"
        except Exception:
            logger.debug(f"[spotiflac] could not use the bypasser at {solver_url}")

    from . import selenium_solver

    if selenium_solver.available():

        def _selenium_solve_with_callback(
            sitekey: str = "",
            siteurl: str = "",
            timeout: int = 45,
            hold_open_seconds: float = 0.0,
            **_ignored,
        ):
            # Stessa firma di SpotiFLAC.core.solver.solve_with_callback: i caller passano
            # (sitekey, challenge_url, timeout, hold_open_seconds) per posizione.
            timeout_value = int(timeout) if timeout else selenium_solver.DEFAULT_TIMEOUT
            return selenium_solver.solve_grant(siteurl, timeout=timeout_value)

        _solver.solve_with_callback = _selenium_solve_with_callback
        _TURNSTILE_SOLVER_PATCHED = True
        logger.info("[spotiflac] Turnstile solver: seleniumbase (in-process, Pure CDP, headless)")
        return "seleniumbase"

    logger.info(
        "[spotiflac] Turnstile solver: native pydoll. Install 'seleniumbase' for a "
        "lighter, more reliable headless solver on desktop."
    )
    return "native"


_LOUD_PREFIXES = ("SpotiFLAC", "pydoll", "websockets", "httpcore", "hpack", "httpx")


@contextlib.contextmanager
def _quiet_spotiflac_console():
    """Keep SpotiFLAC console logs off the terminal while preserving VibraVid's file log."""
    from VibraVid.utils.logger import get_log_file_path

    # Necessario un handle persistente: viene rimosso dal `finally` qui sotto
    # e riportato alla devnull, quindi non va chiuso/riletto per singolo write.
    devnull = open(os.devnull, "w", encoding="utf-8")
    root = logging.getLogger()
    original_basic_config = logging.basicConfig
    original_add_handler = logging.Logger.addHandler
    original_handle = logging.Handler.handle
    added_handler = None

    def _is_loud(name: str) -> bool:
        return name == "SpotiFLAC" or str(name or "").startswith(_LOUD_PREFIXES)

    def _patched_handle(handler, record):
        """Drop SpotiFLAC/library records on every non-file handler, whoever installed it."""
        if not isinstance(handler, logging.FileHandler) and _is_loud(record.name):
            return
        return original_handle(handler, record)

    def _spotiflac_loggers():
        loggers = []
        for name, obj in list(logging.root.manager.loggerDict.items()):
            if not hasattr(obj, "handlers"):
                continue
            if name == "SpotiFLAC" or name.startswith(_LOUD_PREFIXES):
                loggers.append(obj)
        return loggers

    def _silence_console_handlers() -> None:
        for lg in [root, *_spotiflac_loggers()]:
            for handler in list(lg.handlers):
                if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
                    with contextlib.suppress(Exception):
                        handler.setStream(devnull)

    def _ensure_file_handler() -> None:
        nonlocal added_handler
        if any(isinstance(h, logging.FileHandler) for h in root.handlers):
            return
        log_path = get_log_file_path()
        if not log_path:
            return
        try:
            added_handler = logging.FileHandler(log_path, encoding="utf-8")
            added_handler.setFormatter(
                logging.Formatter(
                    "[%(asctime)s.%(msecs)03d] [%(levelname)s] [%(name)s] %(message)s", datefmt="%H:%M:%S"
                )
            )
            root.addHandler(added_handler)
        except Exception:
            added_handler = None

    def _patched_basic_config(**kwargs):
        kwargs["force"] = False
        original_basic_config(**kwargs)
        _silence_console_handlers()
        _ensure_file_handler()

    def _patched_add_handler(logger_obj, handler):
        """Catch console handlers installed mid-run by SpotiFLAC/extension modules."""
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            name = logger_obj.name or ""
            if logger_obj is root or name == "SpotiFLAC" or name.startswith(_LOUD_PREFIXES):
                with contextlib.suppress(Exception):
                    handler.setStream(devnull)
        original_add_handler(logger_obj, handler)

    _silence_console_handlers()
    _ensure_file_handler()
    logging.basicConfig = _patched_basic_config
    logging.Logger.addHandler = _patched_add_handler
    logging.Handler.handle = _patched_handle
    try:
        yield
    finally:
        logging.basicConfig = original_basic_config
        logging.Logger.addHandler = original_add_handler
        logging.Handler.handle = original_handle
        _silence_console_handlers()
        _ensure_file_handler()
        if added_handler is not None:
            with contextlib.suppress(Exception):
                root.removeHandler(added_handler)
                added_handler.close()


def _spotiflac_log_level() -> int:
    """Read DEFAULT.log_level from config at runtime so GUI/config changes apply without a restart."""
    try:
        from VibraVid.utils import config_manager
        from VibraVid.utils.logger import resolve_log_level

        return resolve_log_level(str(config_manager.config.get("DEFAULT", "log_level") or "").upper())
    except Exception:
        return LOG_LEVEL


def _spotiflac_run_level() -> int:
    level = _spotiflac_log_level()
    try:
        os.environ["SPOTIFLAC_LOG_LEVEL"] = logging.getLevelName(level)
    except Exception:
        pass
    _apply_spotiflac_log_level(level)
    return level


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_BOX_CHARS = "╔║╠╚╗╝╣╦╩╬╭╰╮╯┌│├└┐┘┤┬┴┼─═"


def _flush_spotiflac_output(output: str, real_out: IO[str]) -> None:
    """Strip ANSI/box/progress lines from SpotiFLAC output and print meaningful lines."""
    if not output:
        return
    clean = _ANSI_RE.sub("", output)
    lines = [line.rstrip() for line in clean.splitlines() if line.strip() and not line.strip().startswith("Progress:")]
    lines = [
        line
        for line in lines
        if "SESSION SUMMARY" not in line
        and not line.startswith("[RUN]")
        and line[0] not in _BOX_CHARS
        and not line.lstrip().startswith(("Track [", "✓", "✗", "[WARNING]", "[ERROR]", "[INFO]", "[DEBUG]"))
    ]
    for line in lines:
        real_out.write(line + "\n")
    real_out.flush()


_RESULT_RE = re.compile(r"EXT:([A-Za-z0-9\-]+)\s*·\s*([A-Za-z0-9]+)\s*·\s*([\d.]+\s*[KMG]?B)")


def _extract_provider_quality(lines: list[str]) -> tuple[str, str]:
    """Estrae (provider·formato, dimensione) dalla riga ``✓ <track> · EXT:... · FLAC · 14.4 MB``."""
    for line in lines:
        clean = _ANSI_RE.sub("", line).strip()
        m = _RESULT_RE.search(clean)
        if m:
            return f"{m.group(1)} · {m.group(2)}", m.group(3)
    return "", ""


def _unique_dest_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    counter = 1
    while os.path.exists(f"{base} ({counter}){ext}"):
        counter += 1
    return f"{base} ({counter}){ext}"


def _existing_track_file(dest_base: str) -> str | None:
    """Path of an already downloaded copy of this track, if any.

    Matches the exact stem or its duplicate suffix (``<base> (1)``), never
    another title that merely starts with the same text.
    """
    dest_dir = os.path.dirname(dest_base)
    if not os.path.isdir(dest_dir):
        return None
    base_name = os.path.basename(dest_base)
    same_file = re.compile(re.escape(base_name) + r"(?: \(\d+\))?")
    for fname in os.listdir(dest_dir):
        if same_file.fullmatch(os.path.splitext(fname)[0]):
            return os.path.join(dest_dir, fname)
    return None


def _use_minimal_spotify_bar(bar_manager) -> None:
    """CLI row for Spotify: only label and progress bar.

    Spotify extensions rarely report bytes/speed/ETA, so the shared columns
    would draw an empty metric slot and a ``· --:--`` placeholder. Keep the
    same label style and bar, dropping the columns Spotify has no data for.
    """
    progress = getattr(bar_manager, "progress", None)
    if progress is None:
        return
    try:
        from rich.progress import TextColumn

        from VibraVid.core.ui.progress_bar import CustomBarColumn
    except Exception:
        return
    progress.columns = [
        TextColumn("[purple]{task.description}", justify="left"),
        CustomBarColumn(),
    ]


_SHARED_BAR_DEPTH = 0
_SHARED_BAR = None
_SHARED_BAR_CONSOLE = None
_SHARED_BAR_SAVED_CONSOLE = None


def _spotify_console():
    """Console used by Spotify messages: the live bar's console while a CLI batch runs."""
    return _SHARED_BAR_CONSOLE or console


def spotify_print(*args, **kwargs) -> None:
    """Print through the active bar console so messages land above the live row."""
    _spotify_console().print(*args, **kwargs)


def _open_shared_bar():
    """Lazily open the single CLI progress bar shared by a Spotify search/download batch."""
    global _SHARED_BAR, _SHARED_BAR_CONSOLE, _SHARED_BAR_SAVED_CONSOLE
    if _SHARED_BAR is not None:
        return _SHARED_BAR

    import VibraVid.core.ui.bar_manager as _bm

    saved_console = _bm.console
    live_console = None
    if sys.__stdout__ is not None:
        from rich.console import Console as _RichConsole

        live_console = _RichConsole(file=sys.__stdout__, force_terminal=None)
        _bm.console = live_console

    bar_manager = DownloadBarManager(None)
    _use_minimal_spotify_bar(bar_manager)
    if getattr(bar_manager, "_live", None) is not None:
        bar_manager._live.transient = True
    try:
        bar_manager.__enter__()
    except Exception:
        _bm.console = saved_console
        raise

    _SHARED_BAR = bar_manager
    _SHARED_BAR_SAVED_CONSOLE = saved_console
    _SHARED_BAR_CONSOLE = live_console or getattr(getattr(bar_manager, "_live", None), "console", None) or _bm.console
    return bar_manager


def get_shared_bar():
    """Return the shared CLI bar manager when a batch session is active, opening it on demand."""
    if _SHARED_BAR_DEPTH > 0 and not context_tracker.is_gui:
        return _open_shared_bar()
    return None


def _close_shared_bar() -> None:
    global _SHARED_BAR, _SHARED_BAR_CONSOLE, _SHARED_BAR_SAVED_CONSOLE
    bar_manager = _SHARED_BAR
    if bar_manager is None:
        return
    _SHARED_BAR = None
    _SHARED_BAR_CONSOLE = None
    try:
        bar_manager.__exit__(*sys.exc_info())
    except Exception:
        logger.debug("[spotiflac] shared bar close failed", exc_info=True)
    finally:
        import VibraVid.core.ui.bar_manager as _bm

        if _SHARED_BAR_SAVED_CONSOLE is not None:
            _bm.console = _SHARED_BAR_SAVED_CONSOLE
        _SHARED_BAR_SAVED_CONSOLE = None


def _reset_shared_bar(bar_manager, download_id: str | None) -> None:
    """Reuse the shared bar row for the next track (reset percentage and plain-line state)."""
    bar_manager.download_id = download_id
    for key in ("spotiflac", "yt_dlp"):
        bar_manager._line_state.pop(key, None)
    bar_manager._eta_keys.discard("spotiflac")
    progress = getattr(bar_manager, "progress", None)
    if progress:
        task_id = bar_manager.tasks.get("spotiflac")
        if task_id is not None and task_id != "gui":
            try:
                progress.update(task_id, completed=0, speed="", size="", eta=None)
            except Exception:
                pass


@contextlib.contextmanager
def shared_progress_session():
    """Keep one CLI progress row across every Spotify download of a search/batch.

    Nested calls reuse the same row; the Live bar is created only when the first
    track actually starts, so search tables and prompts stay uninterrupted.
    """
    global _SHARED_BAR_DEPTH
    if context_tracker.is_gui:
        yield None
        return
    _SHARED_BAR_DEPTH += 1
    try:
        yield None
    finally:
        _SHARED_BAR_DEPTH -= 1
        if _SHARED_BAR_DEPTH <= 0:
            _SHARED_BAR_DEPTH = 0
            _close_shared_bar()


class _SharedBarProxy:
    """Adapter that makes another downloader (yt-dlp fallback) reuse the Spotify bar row."""

    def __init__(self, manager, download_id: str | None = None):
        self._manager = manager
        if download_id:
            manager.download_id = download_id
        self.tasks = manager.tasks
        self.progress = manager.progress

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def handle_progress_line(self, parsed: dict | None = None):
        if not parsed:
            return
        parsed = dict(parsed)
        parsed["task_key"] = "spotiflac"
        parsed["label"] = "Download"
        parsed.pop("display_label", None)
        return self._manager.handle_progress_line(parsed)

    def finish_all_tasks(self):
        return self._manager.finish_all_tasks()

    def __getattr__(self, name):
        return getattr(self._manager, name)


@contextlib.contextmanager
def _spotiflac_progress_hook(state: dict):
    """Hook SpotiFLAC's real byte progress into *state*.

    SpotiFLAC's JS extension providers call ``ProgressCallback.__call__`` (async)
    from a synchronous callback and close the returned coroutine without running
    it, so ``ProgressManager.enqueue_progress`` never fires for them. We patch
    the callback to run synchronously and record the samples in *state* (pct,
    real, size, speed, eta) with the same helpers the DASH downloader uses.
    The bar renderer is the single writer of the shared DownloadBarManager; if
    no real progress arrives, the caller keeps the bar time-animated.
    """
    try:
        from SpotiFLAC.core.progress import ProgressCallback, ProgressManager
    except Exception:
        yield
        return

    from VibraVid.core.velora.util.formatting import SpeedWindow, estimate_eta, format_size, format_speed

    original_enqueue = ProgressManager.enqueue_progress.__func__
    original_call = ProgressCallback.__call__

    def _hook(cls, item_id, track_name, current_bytes, total_bytes):
        try:
            current = max(0, int(current_bytes or 0))
            total = int(total_bytes or 0)
            # Extensions with a chunked response (qobuz-web) report real bytes but no
            # total: size/speed stay real ("901K/Unknown" like MP4_Downloader), while
            # the percentage/ETA come from the time-animated fallback in the caller.
            if current > 0 or total > 0:
                now = time.monotonic()
                if state.get("_item_id") != item_id:
                    if state.get("_item_id") is not None:
                        # Next track of the same run: restart counters.
                        state["pct"] = 0.0
                        state["real"] = False
                        state["eta"] = None
                    state["_item_id"] = item_id
                    state["_speed_window"] = SpeedWindow()
                    state["_speed_started_at"] = now
                elapsed = now - state.get("_speed_started_at", now)
                # Below 0.1s the delta is not a speed yet (a chunked transfer may deliver
                # the whole file in one sample): report no speed instead of a fake one.
                speed = state["_speed_window"].update(current) if elapsed >= 0.1 else 0.0
                state["size"] = f"{format_size(current)}/{format_size(total) if total > 0 else 'Unknown'}"
                state["speed"] = format_speed(speed)
                if total > 0:
                    if not state["real"]:
                        # First real percentage: drop the time-animated fallback.
                        state["pct"] = 0.0
                        state["real"] = True
                    state["pct"] = max(state["pct"], min(100.0, current * 100.0 / total))
                    state["eta"] = estimate_eta(total - current, speed)
        except Exception:
            pass
        return original_enqueue(cls, item_id, track_name, current_bytes, total_bytes)

    def _sync_progress_call(self, current_bytes, total_bytes):
        """Synchronous ProgressCallback.__call__ for the extension bridge."""
        try:
            now = time.time()
            current = max(0, int(current_bytes or 0))
            total = max(0, int(total_bytes or 0))
            is_final = bool(total and current >= total)
            if (
                not is_final
                and getattr(self, "_last_refresh_time", 0.0) > 0
                and (now - self._last_refresh_time) < 0.1
            ):
                return None
            self._last_refresh_time = now
            self._last_reported_bytes = current
            _hook(
                ProgressManager,
                getattr(self, "_item_id", ""),
                getattr(self, "_track_name", ""),
                current,
                total,
            )
        except Exception:
            pass
        return None

    ProgressManager.enqueue_progress = classmethod(_hook)
    ProgressCallback.__call__ = _sync_progress_call
    try:
        yield
    finally:
        ProgressCallback.__call__ = original_call
        ProgressManager.enqueue_progress = classmethod(original_enqueue)


@contextlib.contextmanager
def _spotiflac_output_sink(callback: Any):
    """Install a SpotiFLAC output sink: every line goes to *callback*, not the terminal.

    Thus ``Track [1/1] ...``, ``✓ ...``, ``SESSION SUMMARY`` and the like no
    longer reach the screen (and do not break the shared bar's Live).
    """
    try:
        from SpotiFLAC.core.output_sink import output_sink
    except Exception:
        yield
        return
    with output_sink(callback):
        yield


def _clear_auth_backoff() -> None:
    """Clear SpotiFLAC auth-backoff files only when SPOTIFLAC_CLEAR_AUTH_BACKOFF=1."""
    if str(os.environ.get("SPOTIFLAC_CLEAR_AUTH_BACKOFF") or "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    try:
        from SpotiFLAC.core.paths import data_dir

        signed_dir = Path(data_dir()) / "signed_sessions"
        if not signed_dir.is_dir():
            return
        cleared = 0
        for path in signed_dir.glob("*.auth-backoff.json"):
            try:
                path.unlink()
                cleared += 1
            except OSError:
                continue
        if cleared:
            logger.info(f"[spotiflac] cleared {cleared} auth backoff file(s) (test override)")
    except Exception:
        logger.debug("[spotiflac] auth backoff reset skipped", exc_info=True)


def _spotify_cache_root() -> Path:
    """Spoty service cache folder: ``.cache/services/spoty``."""
    from VibraVid.utils import config_manager

    return Path(config_manager.base_path) / ".cache" / "services" / "spoty"


def _reset_and_sync_if_missing() -> None:
    """Recreate the local cache mirror if deleted (sessions live in SpotiFLAC's data dir)."""
    root = _spotify_cache_root()
    if root.exists():
        return
    root.mkdir(parents=True, exist_ok=True)
    logger.info("[spotiflac] cache spoty missing, recreated")


def _spotify_signed_dir() -> Path:
    """Mirror of SpotiFLAC's signed sessions under this service's cache."""
    return _spotify_cache_root() / "signed_sessions"


def _sync_signed_sessions_to_cache() -> int:
    """Mirror SpotiFLAC's signed sessions into the service cache; returns files copied."""
    import json

    from SpotiFLAC.core.paths import data_dir

    target = _spotify_signed_dir()
    target.mkdir(parents=True, exist_ok=True)

    source = Path(data_dir()) / "signed_sessions"
    copied = 0
    for path in source.glob("zarz-v2-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not record.get("session_id"):
                continue
            target_path = target / path.name
            if target_path.exists() and target_path.stat().st_mtime >= path.stat().st_mtime:
                continue
            tmp = target_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
            os.replace(tmp, target_path)
            copied += 1
        except Exception:
            logger.debug(f"[spotiflac] session copy skipped for {path.name}")
    return copied


def _read_session_files(directory: Path) -> list[dict]:
    """Legge le sessioni firmate in *directory*, scartando quelle non valide."""
    import json
    from datetime import datetime, timezone

    from SpotiFLAC.core.signed_session_mobile import SignedSessionClient

    sessions = []
    if not directory.is_dir():
        return sessions
    for path in directory.glob("zarz-v2-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        exp = SignedSessionClient._parse_time(record.get("expires_at"))
        now = datetime.now(timezone.utc)
        if record.get("session_id") and exp and exp > now:
            sessions.append({"file": path.name, "expires_at": exp})
    return sessions


def _cached_session_status() -> str:
    """Riepilogo delle sessioni firmate in cache, per sapere se serve un Turnstile.

    Usa ``.cache/services/spoty/signed_sessions`` (se c'è), altrimenti il data
    dir di SpotiFLAC. Ritorna una stringa breve tipo ``"2/4 valid"``.
    """
    try:
        from SpotiFLAC.core.paths import data_dir

        target = _spotify_signed_dir()
        source = Path(data_dir()) / "signed_sessions"
        directory = target if target.is_dir() and any(target.glob("zarz-v2-*.json")) else source
        total = len(list(directory.glob("zarz-v2-*.json"))) if directory.is_dir() else 0
        valid = len(_read_session_files(directory))
        return f"{valid}/{total} valid" if total else ""
    except Exception:
        return ""


def _prewarm_cached_sessions() -> int:
    """Refresh signed sessions early via HMAC (no Turnstile); returns sessions refreshed."""
    import asyncio
    import json
    from datetime import datetime, timedelta, timezone

    try:
        from SpotiFLAC.core.signed_session_mobile import client_from_manifest

        extensions_root = Path(__file__).resolve().parent / "extensions"
        if not extensions_root.is_dir():
            return 0
    except Exception:
        return 0

    refreshed = 0
    for manifest_path in sorted(extensions_root.glob("*/manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        signed = manifest.get("signedSession")
        if not isinstance(signed, dict):
            continue
        try:
            client = client_from_manifest(signed)
        except Exception:
            continue
        # Salta le estensioni senza sessione o già scadute (quelle richiedono
        # un Turnstile: il refresh non è applicabile).
        if not (client.session_id and client.session_secret):
            continue
        expires = client._parse_time(client.expires_at)
        if not expires or expires <= datetime.now(timezone.utc):
            continue
        # Rinnovo anticipato: quando manca meno del 25% della vita utile tra
        # refresh_after ed expires_at, oppure se refresh_after è entro 30 min.
        refresh_at = client._parse_time(client.refresh_after)
        now = datetime.now(timezone.utc)
        due = False
        if refresh_at:
            window = max(timedelta(0), expires - refresh_at)
            due = now >= refresh_at - max(window * 0.25, timedelta(minutes=30))
        else:
            due = (expires - now) <= timedelta(hours=2)
        if not due:
            continue
        try:
            asyncio.run(client._refresh())
            refreshed += 1
            logger.info(f"[spotiflac] prewarmed signed session for {manifest_path.parent.name}")
        except Exception:
            logger.debug(f"[spotiflac] session prewarm skipped for {manifest_path.parent.name}")
    return refreshed


@contextlib.contextmanager
def _spotify_bar_context(download_id: str):
    shared = get_shared_bar()
    if shared is not None:
        _reset_shared_bar(shared, download_id)
        yield shared
        return
    from rich.console import Console as _RichConsole

    import VibraVid.core.ui.bar_manager as _bm

    saved_console = _bm.console
    if not context_tracker.is_gui and sys.__stdout__ is not None:
        _bm.console = _RichConsole(file=sys.__stdout__, force_terminal=None)
    try:
        bar_manager = DownloadBarManager(download_id)
        _use_minimal_spotify_bar(bar_manager)
        if getattr(bar_manager, "_live", None) is not None:
            bar_manager._live.transient = True
        with bar_manager:
            yield bar_manager
    finally:
        _bm.console = saved_console


def _pretty_provider_name(name: str) -> str:
    text = str(name or "").strip()
    if text.startswith("ext:"):
        text = text[4:]
    return text.replace("-web", "").replace("_", " ").title()


class _ProviderAttemptHandler(logging.FileHandler):
    """Show each provider SpotiFLAC tries before moving to the next one.

    Subclasses FileHandler so `_quiet_spotiflac_console` lets the record through:
    its filter drops every non-file handler while a download runs.
    """

    def __init__(self) -> None:
        super().__init__(os.devnull, mode="w", encoding="utf-8", delay=True)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        if "Trying:" not in msg:
            return
        match = re.search(r"\[([^\]]+)\]\s+Trying:", msg)
        if match:
            spotify_print(f"[yellow]Try[/yellow] {_pretty_provider_name(match.group(1))}")


class SpotiflacDownloader:
    """SpotiFLAC wrapper driving the shared Download bar and hiding native output."""

    def __init__(
        self,
        url: str,
        output_dir: str,
        filename: str | None = None,
        artist: str = "",
        title: str = "",
        album: str = "",
        year: str = "",
        cover: str = "",
        track_number: int | None = None,
        duration_seconds: int | None = None,
        album_artist: str = "",
        services: list[str] | None = None,
        quality: str = "LOSSLESS",
        download_id: str | None = None,
        site_name: str = "",
        defer_failure: bool = False,
    ) -> None:
        self.url = url
        self.output_dir = Path(output_dir)
        self.filename = filename
        self.artist = artist
        self.title = title
        self.album = album
        self.year = year
        self.cover = cover
        self.track_number = track_number
        self.duration_seconds = duration_seconds
        self.album_artist = album_artist
        self.services = list(services or _PROVIDER_CHAIN)
        self.quality = quality
        self.download_id = download_id or context_tracker.download_id or uuid.uuid4().hex
        self._tracking_started = False
        self.result_provider = ""
        self.result_format = ""
        self.result_size = ""
        self.skipped = False
        self.site_name = site_name
        self._defer_failure = defer_failure

    def _ensure_binaries(self) -> None:
        """Prioritize VibraVid's managed tools so SpotiFLAC uses its bundled Node runtime."""
        dirs: list[str] = []
        for _getter in (get_ffprobe_path, get_ffmpeg_path):
            _tool = _getter()
            if _tool and os.path.exists(_tool):
                dirs.append(os.path.dirname(_tool))

        try:
            from VibraVid.setup.binary_paths import binary_paths

            dirs.append(binary_paths.get_tools_directory())
        except Exception:
            pass

        for _tool_dir in dirs:
            if not _tool_dir:
                continue
            path_entries = os.environ.get("PATH", "").split(os.pathsep)
            normalized_tool_dir = os.path.normcase(os.path.abspath(_tool_dir))
            path_entries = [
                entry for entry in path_entries if os.path.normcase(os.path.abspath(entry)) != normalized_tool_dir
            ]
            path_entries.insert(0, _tool_dir)
            os.environ["PATH"] = os.pathsep.join(path_entries)

    def _dest_base(self) -> str:
        path_components, filename = map_song_path(
            artist=self.artist,
            album=self.album,
            title=self.title,
            year=self.year,
            track_number=self.track_number,
        )
        return os.path.join(str(self.output_dir), *path_components, filename)

    def start(self) -> tuple[Path | None, bool, str | None]:
        self._ensure_binaries()
        _patch_pydoll_preferences()
        _install_bundled_extensions()
        _ensure_extension_registry()
        _patch_extension_compat_guard()
        _patch_extension_rmtree_race()
        _install_turnstile_solver()
        _clear_auth_backoff()
        _reset_and_sync_if_missing()
        try:
            _sync_signed_sessions_to_cache()
        except Exception:
            logger.debug("[spotiflac] session cache sync skipped", exc_info=True)
        _prewarm_cached_sessions()
        try:
            # Mirror again after prewarm refreshed the real sessions in ~/.spotiflac.
            _sync_signed_sessions_to_cache()
        except Exception:
            logger.debug("[spotiflac] session cache sync skipped", exc_info=True)
        session_status = _cached_session_status()
        if session_status:
            logger.info(f"[spotiflac] signed sessions in cache: {session_status}")
        sources = " -> ".join(
            s.replace("ext:", "").replace("-web", "").replace("_", " ").title() for s in self.services
        ) or "YouTube Music"
        spotify_print(f"[yellow]Source:[/yellow] [cyan]{self.quality.title()}[/cyan] [dim]· {sources} · fallback YouTube Music[/dim]")
        os.environ["SPOTIFLAC_PROGRESS_BARS"] = "0"

        try:
            from SpotiFLAC import SpotiFLAC
        except Exception as exc:
            msg = f"SpotiFLAC not available: {exc}"
            logger.exception(msg)
            spotify_print(f"[red]{msg}")
            if not self._defer_failure:
                self._complete(success=False, error=msg)
            return None, False, msg

        dest_base = self._dest_base()

        existing = _existing_track_file(dest_base)
        if existing:
            spotify_print(f"[yellow]File already exist: [white]{existing}")
            context_tracker.report_download_success()
            self.skipped = True
            self._complete(success=True, path=existing)
            return Path(existing), False, None

        dest_dir = os.path.dirname(dest_base)

        os.makedirs(dest_dir, exist_ok=True)

        output_path = str(self.output_dir / self.filename) if self.filename else str(self.output_dir)
        if self.download_id:
            track_label = f"{self.artist} - {self.title}" if self.artist and self.title else ""
            download_tracker.start_download(
                self.download_id,
                track_label or self.title or context_tracker.title or self.url,
                self.site_name or context_tracker.site_name or "spotiflac",
                context_tracker.media_type or "song",
                path=output_path,
                poster=self.cover or None,
            )
            download_tracker.update_status(self.download_id, "Downloading ...")
            self._tracking_started = True

            try:
                with tempfile.TemporaryDirectory() as temp_dir:
                    # SpotiFLAC prints output and progress to native streams:
                    # we attach everything to an output sink (no line reaches
                    # the screen) and stream real progress onto the shared bar.
                    captured: list[str] = []

                    def _sink(line: str) -> None:
                        captured.append(line)
                        text = _ANSI_RE.sub("", str(line)).strip()
                        if "✗" in text:
                            try:
                                after = text.rsplit("]", 1)[1].strip()
                                pname, err = after.split("·", 1)
                                spotify_print(
                                    f"[yellow]{_pretty_provider_name(pname.strip())} failed:[/yellow] {err.strip()}"
                                )
                            except Exception:
                                pass

                    real_out = sys.stdout
                    state = {"pct": 0.0, "real": False, "done": False}
                    # Il titolo è già stampato sopra ("Title: ..."): la riga della
                    # barra mostra solo "Download" per non ripeterlo. display_label
                    # conserva il nome del brano per il tracker GUI.
                    track_label = f"{self.artist} - {self.title}" if self.artist else self.title

                    def _bar_line(pct: float, speed: str | None = None) -> dict:
                        """Row payload in the same shape the MP4/DASH downloaders emit."""
                        return {
                            "task_key": "spotiflac",
                            "label": "Download",
                            "display_label": track_label,
                            "pct": pct,
                            "size": state.get("size", ""),
                            "speed": state.get("speed", "") if speed is None else speed,
                            "eta": state.get("eta") if state["real"] else None,
                        }

                    def _run_bar(bar_manager: DownloadBarManager) -> None:
                        def _animate() -> None:
                            while not state["done"]:
                                pct = state["pct"]
                                if not state["real"] and pct < 90:
                                    # Provider still resolving: keep the row alive until real bytes arrive.
                                    pct = state["pct"] = min(90.0, pct + 2.5)
                                bar_manager.handle_progress_line(_bar_line(pct))
                                time.sleep(0.2)

                        animator = threading.Thread(target=_animate, daemon=True)
                        animator.start()
                        try:
                            _engine_logger = logging.getLogger("SpotiFLAC.application.download_engine")
                            _old_level, _old_prop = _engine_logger.level, _engine_logger.propagate
                            _attempt_handler = _ProviderAttemptHandler()
                            _engine_logger.addHandler(_attempt_handler)
                            _engine_logger.setLevel(logging.INFO)
                            _engine_logger.propagate = False
                            try:
                                with _quiet_spotiflac_console():
                                    SpotiFLAC(
                                        self.url,
                                        temp_dir,
                                        services=self.services,
                                        quality=self.quality,
                                        embed_lyrics=False,
                                        enrich_metadata=False,
                                        sync_extensions=False,
                                        allow_fallback=True,
                                        log_level=_spotiflac_run_level(),
                                    )
                            finally:
                                _engine_logger.removeHandler(_attempt_handler)
                                _engine_logger.setLevel(_old_level)
                                _engine_logger.propagate = _old_prop
                        finally:
                            state["done"] = True
                            animator.join(timeout=1)
                            detail, detail_size = _extract_provider_quality(captured)
                            if detail:
                                if " · " in detail:
                                    self.result_provider, self.result_format = detail.split(" · ", 1)
                                else:
                                    self.result_provider, self.result_format = detail, ""
                                self.result_size = detail_size
                            # The transfer is over either way: close the bar at 100% so it never stays
                            # frozen at the last tracked byte when the provider line is missing.
                            state["eta"] = 0.0
                            bar_manager.handle_progress_line(_bar_line(100.0))
                            time.sleep(0.3)

                    with (
                        _spotify_bar_context(self.download_id) as bar_manager,
                        _spotiflac_progress_hook(state),
                        _spotiflac_output_sink(_sink),
                    ):
                        _run_bar(bar_manager)

                    _flush_spotiflac_output("\n".join(captured), real_out)

                    if self.result_provider:
                        spotify_print(
                            f"[green]{self.result_provider} · {self.result_format} · {self.result_size}[/green]"
                        )

                    files = [str(p) for p in Path(temp_dir).iterdir() if p.is_file()]
                    if not files:
                        msg = f"No audio file produced by SpotiFLAC for '{self.title}'."
                        logger.warning(msg)
                        gate = False
                        for line in captured:
                            detail = _ANSI_RE.sub("", line).strip()
                            if detail and any(k in detail for k in ("FAILED", "WARNING", "ERROR")):
                                spotify_print(f"[dim]{detail}[/dim]")
                            if detail and any(
                                k in detail.lower()
                                for k in ("turnstile", "verification", "signed session", "community")
                            ):
                                gate = True
                        if gate:
                            from . import selenium_solver

                            if not selenium_solver.available() and not _detect_local_turnstile_solver():
                                spotify_print(
                                    "[yellow]Verification failed. Install 'seleniumbase' for a reliable "
                                    "headless solver (pip install seleniumbase), or keep the Docker "
                                    "bypasser running, then retry.[/yellow]"
                                )
                        if not self._defer_failure:
                            self._complete(success=False, error=msg)
                        return None, False, msg

                    downloaded_file = files[0]
                    final_ext = os.path.splitext(downloaded_file)[1] or ".flac"
                    dest_path = f"{dest_base}{final_ext}"

                    dest_path = _unique_dest_path(dest_path)
                    shutil.move(downloaded_file, dest_path)
                    logger.info(f"[spotiflac] Moved to: {dest_path}")
                    context_tracker.report_download_success()

                    lyrics_result = None
                    try:
                        lyrics_result = get_lyrics(
                            title=self.title,
                            artist=self.artist,
                            album=self.album,
                            duration_seconds=self.duration_seconds,
                        )
                    except Exception:
                        logger.exception(f"[spotiflac] lyrics lookup crash per {self.title!r}")

                    final_path = process_song(
                        file_path=dest_path,
                        title=self.title,
                        artist=self.artist,
                        album=self.album,
                        year=self.year,
                        track_number=self.track_number,
                        cover_url=self.cover,
                        album_artist=self.album_artist,
                        lyrics=(lyrics_result or {}).get("lyrics"),
                    )

                    self._complete(success=True, path=final_path)
                    return Path(final_path), False, None

            except Exception as exc:
                logger.exception(f"[spotiflac] download crash per {self.title!r}: {exc}")
                spotify_print(f"[red]SpotiFLAC download failed: {exc}")
                if not self._defer_failure:
                    self._complete(success=False, error=str(exc))
                return None, True, str(exc)

    def _complete(self, *, success: bool, path: str | None = None, error: str | None = None) -> None:
        if self._tracking_started and self.download_id:
            download_tracker.complete_download(self.download_id, success=success, path=path, error=error)
            self._tracking_started = False
