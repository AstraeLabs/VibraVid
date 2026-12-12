# 09.12.26

import atexit
import logging
import os
import re
import threading
import time

from rich.console import Console
from rich.markup import escape

from VibraVid.utils import config_manager
from VibraVid.vpn import mihomo
from VibraVid.vpn.base import Node, Provider, VpnError
from VibraVid.vpn.country import country_code
from VibraVid.vpn.provider import PROVIDERS

logger = logging.getLogger(__name__)
console = Console()

SECTION = "VPN"
DEFAULT_PROVIDER = "v2rayn"
ACTIVE = "active"
OFF_VALUES = frozenset({"", "off", "none", "no", "false", "0"})
GROUP_ORDER_LAST = ("?", "info", "unsupported")
FAILURE_RETRY = 30.0  # seconds a failed start is answered from memory (one search asks for the proxy many times), then it is tried again

_lock = threading.Lock()
_cores: dict[tuple[str, str, str], mihomo.Core] = {}
_failures: dict[tuple[str, str, str], tuple[str, float]] = {}  # message, when
_atexit_registered = False


def _setting(key: str, data_type: type = str, default=None):
    try:
        return config_manager.config.get(SECTION, key, data_type, default=default)
    except Exception:
        return default


def _printable(text: str) -> str:
    """*text* as the console can write it: node names are often Chinese, a cp1252 console gets "?" instead of an error."""
    encoding = console.encoding or "utf-8"
    return text.encode(encoding, "replace").decode(encoding)


def node_spec() -> str | None:
    """The nodes asked for (``[VPN] node`` or ``--vpn``), or None when the VPN is off."""
    value = str(_setting("node", str, "") or "").strip()
    return None if value.lower() in OFF_VALUES else value


def enabled() -> bool:
    return node_spec() is not None


def provider() -> Provider:
    """The provider of ``[VPN] provider``, with its ``[VPN.<name>]`` settings."""
    name = str(_setting("provider", str, DEFAULT_PROVIDER) or DEFAULT_PROVIDER).strip().lower()
    cls = PROVIDERS.get(name)
    if cls is None:
        raise VpnError(f"Unknown [VPN] provider {name!r} (available: {', '.join(PROVIDERS)})")
    settings = _setting(name, dict, {})
    return cls(settings if isinstance(settings, dict) else {})


def select_nodes(nodes: list[Node], spec: str) -> list[Node]:
    """The nodes *spec* asks for: ``active``, or comma-separated countries / parts of a node name."""
    usable = [n for n in nodes if n.usable]
    if spec.strip().lower() == ACTIVE:
        active = next((n for n in nodes if n.active), None)
        if active is None:
            raise VpnError("No node is selected in the VPN app: select one there, or ask for a country (e.g. --vpn IT)")
        if active.info:
            raise VpnError(f"The node selected in the VPN app ({active.name!r}) is a subscription info entry, not a server: select a real node or ask for a country")
        if not active.usable:
            raise VpnError(f"The node selected in the VPN app ({active.name!r}) is a {active.kind} node, which VibraVid cannot run")
        return [active]

    chosen: list[Node] = []
    for part in (p.strip() for p in re.split(r"[,|]", spec)):
        if not part:
            continue
        code = country_code(part)
        matches = [n for n in usable if code and n.country == code]
        if not matches:
            matches = [n for n in usable if part.lower() in n.name.lower()]
        if not matches:
            countries = ", ".join(sorted({n.country for n in usable if n.country}))
            raise VpnError(f"No VPN node matches {part!r}" + (f" (countries: {countries})" if countries else " (no usable node: update the subscription)"))
        chosen += [m for m in matches if m not in chosen]
    if not chosen:
        raise VpnError("[VPN] node / --vpn is empty")
    return chosen


def spec_problem(spec) -> str | None:
    """Why *spec* cannot be used (provider or node), else None. Reads the nodes, never starts the core."""
    spec = str(spec or "").strip()
    if spec.lower() in OFF_VALUES:
        return None
    try:
        select_nodes(provider().load_nodes(), spec)
    except VpnError as exc:
        return str(exc)
    return None


def _pick_port() -> int:
    try:
        port = max(0, int(_setting("port", int, 0) or 0))
    except (TypeError, ValueError):
        port = 0
    if port and all(c.port != port for c in _cores.values() if c.running):
        if not mihomo.port_is_free(port):
            raise VpnError(f"[VPN] port {port} is in use: pick another one, or 0 for any free port")
        return port
    return mihomo.free_port()


def _start(source: Provider, spec: str) -> mihomo.Core:
    nodes = select_nodes(source.load_nodes(), spec)
    binary = mihomo.find_binary(source.core_binary())
    port = _pick_port()
    workdir = os.path.join(config_manager.base_path, ".cache", "vpn", f"{os.getpid()}-{port}")
    try:
        core = mihomo.start(nodes, binary, port, workdir)
    except VpnError as exc:
        raise VpnError(f"{source.label} {spec}: {exc}") from exc
    console.print(_printable(f"[cyan]VPN[/] {source.label} {escape(spec)} -> [bold]{escape(core.node)}[/] ({core.delay_ms} ms, {core.nodes_up}/{len(nodes)} nodes up) on 127.0.0.1:{port}"))
    logger.info(f"VPN core for {source.label} {spec!r}: {core.node} on 127.0.0.1:{port}")
    return core


def proxy_url() -> str | None:
    """``http://127.0.0.1:<port>`` of the core for the nodes asked for (started on first use), or None when off."""
    global _atexit_registered
    spec = node_spec()
    if spec is None:
        return None
    source = provider()
    key = (source.name, source.location(), spec.lower())
    with _lock:
        core = _cores.get(key)
        message, failed_at = _failures.get(key, ("", 0.0))
        if core is not None and core.running:
            return core.url
        if core is not None:  # it exited on its own: free its folder, the next one takes its port
            logger.warning(f"VPN core on 127.0.0.1:{core.port} exited (code {core.process.returncode}): starting it again")
            mihomo.stop(_cores.pop(key))
        if message and time.monotonic() - failed_at < FAILURE_RETRY:
            raise VpnError(message)
        try:
            core = _start(source, spec)
        except VpnError as exc:
            _failures[key] = (str(exc), time.monotonic())
            raise
        _failures.pop(key, None)
        if not _atexit_registered:
            atexit.register(stop_all)
            _atexit_registered = True
        _cores[key] = core
        return core.url


def stop_all() -> None:
    """Stop every core this process started (registered with atexit)."""
    with _lock:
        cores = list(_cores.values())
        _cores.clear()
        _failures.clear()
    for core in cores:
        mihomo.stop(core)


def print_nodes() -> bool:
    """``--vpn-list``: the provider's nodes grouped by country (names only, never credentials)."""
    try:
        source = provider()
        location = source.location()
        nodes = source.load_nodes()
    except VpnError as exc:
        console.print(_printable(f"[red]{escape(str(exc))}"))
        return False

    groups: dict[str, list[Node]] = {}
    for node in nodes:
        key = "info" if node.info else (node.country or "?") if node.proxy else "unsupported"
        groups.setdefault(key, []).append(node)
    usable = sum(1 for n in nodes if n.usable)
    console.print(_printable(f"[cyan]VPN[/] {source.label} {escape(location)}: {len(nodes)} entries, {usable} usable nodes"))
    for key in sorted(groups, key=lambda k: (k in GROUP_ORDER_LAST, -len(groups[k]), k)):
        names = " · ".join(
            f"{escape(n.name)}{' [green](active)[/]' if n.active else ''}" + (f" [dim]({n.kind})[/]" if key == "unsupported" else "")
            for n in groups[key]
        )
        console.print(_printable(f"  [bold]{key:<11}[/] {len(groups[key]):>3}  {names}"))
    console.print("[dim]Pick with a country code or part of a name: --vpn IT, --vpn JP,US, --vpn active[/]")
    return True
