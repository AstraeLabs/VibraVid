# 09.12.26

import json
import os
import sqlite3
import sys
from pathlib import Path

from VibraVid.vpn.base import Node, Provider, VpnError, is_info_entry
from VibraVid.vpn.country import country_of

DB_FILE = os.path.join("guiConfigs", "guiNDB.db")
GUI_CONFIG_FILE = os.path.join("guiConfigs", "guiNConfig.json")
CORE_FILE = os.path.join("bin", "mihomo", "mihomo.exe" if sys.platform == "win32" else "mihomo")
CONFIG_TYPES = {1: "vmess", 3: "ss", 4: "socks5", 5: "vless", 6: "trojan", 7: "hysteria2", 8: "tuic", 10: "http", 11: "anytls"}
OTHER_TYPE_NAMES = {2: "custom", 9: "wireguard", 101: "group", 102: "chain"}
TRANSPORTS = {"", "tcp", "raw", "ws", "grpc"}
SERVER_NAME_FIELD = {"vmess": "servername", "vless": "servername"}  # the other TLS types use "sni"


def _json_field(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _split(value) -> list[str]:
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def mihomo_proxy(row: dict) -> dict | None:
    """The mihomo proxy (without its name) of a v2rayN row, or None when its type or transport is not supported."""
    kind = CONFIG_TYPES.get(row.get("ConfigType"))
    proto = _json_field(row.get("ProtoExtra"))
    trans = _json_field(row.get("TransportExtra"))
    secret = row.get("Password") or row.get("Id") or ""
    security = str(row.get("StreamSecurity") or "").lower()
    network = str(row.get("Network") or "").lower()
    sni = row.get("Sni") or ""
    if kind is None or not row.get("Address") or not row.get("Port"):
        return None
    if kind in ("vmess", "vless", "trojan") and network not in TRANSPORTS:
        return None

    proxy = {"type": kind, "server": row["Address"], "port": int(row["Port"]), "udp": True}
    if kind == "vmess":
        proxy.update(uuid=secret, alterId=int(row.get("AlterId") or 0), cipher=row.get("Security") or proto.get("VmessSecurity") or "auto")
    elif kind == "vless":
        proxy["uuid"] = secret
        if proto.get("Flow") or row.get("Flow"):
            proxy["flow"] = proto.get("Flow") or row.get("Flow")
    elif kind == "ss":
        proxy.update(cipher=row.get("Security") or proto.get("SsMethod") or proto.get("Method") or "", password=secret)
    elif kind in ("trojan", "anytls"):
        proxy["password"] = secret
    elif kind == "hysteria2":
        proxy["password"] = secret
        if proto.get("SalamanderPass"):
            proxy.update({"obfs": "salamander", "obfs-password": proto["SalamanderPass"]})
        if proto.get("Ports") or row.get("Ports"):
            proxy["ports"] = proto.get("Ports") or row.get("Ports")
    elif kind == "tuic":
        proxy.update({
            "uuid": row.get("Username") or row.get("Id") or "",
            "password": row.get("Password") or row.get("Security") or "",
            "congestion-controller": row.get("HeaderType") or "bbr",
            "alpn": _split(row.get("Alpn")) or ["h3"],
        })
    elif kind in ("socks5", "http"):
        if row.get("Username"):
            proxy["username"] = row["Username"]
        if secret:
            proxy["password"] = secret

    if security in ("tls", "reality") or kind in ("hysteria2", "tuic", "anytls"):
        if kind in ("vmess", "vless", "socks5", "http"):
            proxy["tls"] = True
        if sni:
            proxy[SERVER_NAME_FIELD.get(kind, "sni")] = sni
        proxy["skip-cert-verify"] = str(row.get("AllowInsecure") or "").lower() == "true"
        if row.get("Fingerprint") and kind in ("vmess", "vless", "trojan", "anytls"):
            proxy["client-fingerprint"] = row["Fingerprint"]
        if row.get("Alpn") and kind != "tuic":
            proxy["alpn"] = _split(row["Alpn"])
    if security == "reality":
        proxy["reality-opts"] = {"public-key": row.get("PublicKey") or "", "short-id": row.get("ShortId") or ""}

    if kind in ("vmess", "vless", "trojan"):
        path = trans.get("Path") or row.get("Path") or ""
        host = trans.get("Host") or row.get("RequestHost") or ""
        if network == "ws":
            proxy["network"] = "ws"
            proxy["ws-opts"] = {"path": path or "/", **({"headers": {"Host": host}} if host else {})}
        elif network == "grpc":
            proxy["network"] = "grpc"
            proxy["grpc-opts"] = {"grpc-service-name": trans.get("GrpcServiceName") or path}
    return proxy


class V2RayNProvider(Provider):
    name = "v2rayn"
    label = "v2rayN"

    def folder(self) -> str:
        """The v2rayN folder of ``[VPN.v2rayn] path`` (the guiNDB.db file itself is accepted too)."""
        raw = str(self.settings.get("path") or "").strip().strip('"')
        if not raw:
            raise VpnError("[VPN.v2rayn] path is empty: set it to your v2rayN folder (the one with v2rayN.exe)")
        path = os.path.abspath(os.path.expanduser(raw))
        if os.path.isfile(path):
            path = os.path.dirname(os.path.dirname(path)) if path.lower().endswith(".db") else os.path.dirname(path)
        if not os.path.isfile(os.path.join(path, DB_FILE)):
            raise VpnError(f"[VPN.v2rayn] path {raw!r} is not a v2rayN folder: {DB_FILE} not found (open v2rayN once and import a subscription)")
        return path

    def location(self) -> str:
        return self.folder()

    def core_binary(self) -> str | None:
        return os.path.join(self.folder(), CORE_FILE)

    def _active_id(self, path: str) -> str | None:
        try:
            with open(os.path.join(path, GUI_CONFIG_FILE), encoding="utf-8-sig") as fh:
                return str(json.load(fh).get("IndexId") or "") or None
        except (OSError, ValueError):
            return None

    def load_nodes(self) -> list[Node]:
        path = self.folder()
        db_uri = Path(os.path.join(path, DB_FILE)).resolve().as_uri() + "?mode=ro"
        active_id = self._active_id(path)
        try:
            con = sqlite3.connect(db_uri, uri=True)
            try:
                con.row_factory = sqlite3.Row
                rows = [dict(r) for r in con.execute("select * from ProfileItem order by rowid")]
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise VpnError(f"Cannot read the v2rayN nodes in {path}: {exc}") from exc

        nodes = []
        for row in rows:
            remarks = str(row.get("Remarks") or "").strip()
            name = remarks or f"{row.get('Address')}:{row.get('Port')}"
            ctype = row.get("ConfigType")
            info = is_info_entry(remarks)  # not *name*: the ":" of an address would make a nameless node an info entry
            nodes.append(Node(
                id=str(row.get("IndexId") or ""),
                name=name,
                kind=CONFIG_TYPES.get(ctype) or OTHER_TYPE_NAMES.get(ctype, f"type {ctype}"),
                country=None if info else country_of(name),
                active=bool(active_id) and str(row.get("IndexId")) == active_id,
                info=info,
                proxy=mihomo_proxy(row),
            ))
        return nodes
