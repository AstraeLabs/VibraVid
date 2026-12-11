# 09.12.26

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

from VibraVid.utils.system.proc import terminate_process
from VibraVid.vpn.base import Node, VpnError

GROUP = "vibravid"
HEALTH_URL = "https://www.gstatic.com/generate_204"
HEALTH_TIMEOUT_MS = 6000
START_TIMEOUT = 20.0
STOP_TIMEOUT = 3.0
API_TIMEOUT = 10.0
BINARY_NAME = "mihomo.exe" if sys.platform == "win32" else "mihomo"


@dataclass
class Core:
    port: int
    controller: int
    secret: str
    process: subprocess.Popen
    workdir: str
    node: str = ""          # name of the node carrying the traffic
    delay_ms: int = 0
    nodes_up: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self.process.poll() is None


def find_binary(*candidates: str | None) -> str:
    """The first existing mihomo among *candidates*, else ``mihomo`` on PATH."""
    for candidate in filter(None, candidates):
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("mihomo")
    if found:
        return found
    shipped = next(filter(None, candidates), None)
    raise VpnError(f"mihomo not found: expected {shipped} or 'mihomo' on PATH" if shipped else "mihomo not found on PATH")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name == "posix":  # the closed connections of a core that just exited do not keep the port (on Windows the option would hide a listener)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def proxy_name(index: int, node: Node) -> str:
    return f"{index:03d} {node.name}"


def build_config(nodes: list[Node], port: int, controller: int, secret: str) -> dict:
    """One local mixed port, the nodes in a url-test group (fastest answering node), every connection through it."""
    proxies = [{**node.proxy, "name": proxy_name(i, node)} for i, node in enumerate(nodes) if node.proxy]
    return {
        "mixed-port": port,
        "bind-address": "127.0.0.1",
        "allow-lan": False,
        "mode": "rule",
        "log-level": "warning",
        "ipv6": False,
        "external-controller": f"127.0.0.1:{controller}",
        "secret": secret,
        "proxies": proxies,
        "proxy-groups": [{
            "name": GROUP,
            "type": "url-test",
            "proxies": [p["name"] for p in proxies],
            "url": HEALTH_URL,
            "interval": 600,
            "tolerance": 150,
        }],
        "rules": [f"MATCH,{GROUP}"],
    }


def _api(core: Core, path: str, timeout: float = API_TIMEOUT) -> dict:
    """GET on the core's controller, never through a proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{core.controller}{path}", headers={"Authorization": f"Bearer {core.secret}"})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def _log_tail(log_path: str, lines: int = 8) -> str:
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            return " | ".join(line.strip() for line in fh.readlines()[-lines:] if line.strip())
    except OSError:
        return ""


def _write_private(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _wait_ready(core: Core, log_path: str) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if not core.running:
            raise VpnError(f"mihomo exited at start (code {core.process.returncode}): {_log_tail(log_path)}")
        try:
            _api(core, "/version", timeout=1.0)
            return
        except (OSError, ValueError):
            time.sleep(0.2)
    raise VpnError(f"mihomo did not start within {START_TIMEOUT:.0f}s: {_log_tail(log_path)}")


def _health_check(core: Core) -> dict[str, int]:
    """Latency of every node of the group (only the ones that answered)."""
    query = urllib.parse.urlencode({"url": HEALTH_URL, "timeout": HEALTH_TIMEOUT_MS})
    try:
        result = _api(core, f"/group/{GROUP}/delay?{query}", timeout=HEALTH_TIMEOUT_MS / 1000 + 10)
    except (OSError, ValueError):
        return {}
    return {name: int(ms) for name, ms in result.items() if isinstance(ms, (int, float)) and ms > 0}


def start(nodes: list[Node], binary: str, port: int, workdir: str) -> Core:
    """Start the core on *port* with *nodes*; raise VpnError when it does not start or no node answers."""
    controller = free_port()
    secret = secrets.token_hex(16)
    config_path = os.path.join(workdir, "config.yaml")
    log_path = os.path.join(workdir, "core.log")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    names = {proxy_name(i, n): n.name for i, n in enumerate(nodes)}
    core: Core | None = None

    try:
        os.makedirs(workdir, exist_ok=True)
        _write_private(config_path, json.dumps(build_config(nodes, port, controller, secret), ensure_ascii=False))
        with open(log_path, "wb") as log:
            process = subprocess.Popen([binary, "-d", workdir, "-f", config_path], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
        core = Core(port=port, controller=controller, secret=secret, process=process, workdir=workdir)
        _wait_ready(core, log_path)
    except BaseException as exc:  # Ctrl+C included: neither the core nor its folder may stay behind
        if core is not None:
            stop(core)
        else:
            shutil.rmtree(workdir, ignore_errors=True)
        if isinstance(exc, OSError):
            raise VpnError(f"mihomo cannot be started ({binary}): {exc}") from exc
        raise
    finally:
        try:
            os.remove(config_path)  # holds the node credentials; the core has read it (or failed)
        except OSError:
            pass

    try:
        delays = _health_check(core)
        if not delays:
            raise VpnError(f"No node answered ({len(nodes)} tried): update the subscription or ask for another country")
    except BaseException:
        stop(core)
        raise
    try:
        current = str(_api(core, f"/proxies/{GROUP}").get("now") or "")
    except (OSError, ValueError):
        current = ""
    if current not in delays:
        current = min(delays, key=delays.get)
    core.node, core.delay_ms, core.nodes_up = names.get(current, current), delays[current], len(delays)
    return core


def stop(core: Core) -> None:
    terminate_process(core.process, STOP_TIMEOUT)
    shutil.rmtree(core.workdir, ignore_errors=True)
