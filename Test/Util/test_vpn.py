# 09.12.26

"""[VPN] / --vpn: nodes from a provider (v2rayN), picked by country or name, run in mihomo, used as the proxy."""

import io
import json
import os
import sqlite3
import sys
from argparse import Namespace
from types import SimpleNamespace

import pytest
from rich.console import Console

from VibraVid import vpn
from VibraVid.core.run_plan import RunPlan
from VibraVid.utils import config_manager, http_client
from VibraVid.vpn import manager, mihomo
from VibraVid.vpn.country import country_code, country_of
from VibraVid.vpn.provider.v2rayn import V2RayNProvider, mihomo_proxy

COLUMNS = (
    "IndexId", "ConfigType", "Remarks", "Address", "Port", "Password", "Username", "Network", "StreamSecurity", "AllowInsecure",
    "Sni", "Alpn", "Fingerprint", "PublicKey", "ShortId", "ProtoExtra", "TransportExtra", "AlterId", "Flow", "Id", "Security",
    "HeaderType", "Path", "RequestHost", "Ports",
)
SECRET = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
ROWS = {
    "info": {"IndexId": "1", "ConfigType": 7, "Remarks": "剩余流量：246.68 GB", "Address": "10.0.0.1", "Port": 443, "Password": SECRET},
    "it_vless": {"IndexId": "2", "ConfigType": 5, "Remarks": "[Italy] 意大利中转", "Address": "104.16.0.1", "Port": 2083, "Password": SECRET,
                 "Network": "ws", "StreamSecurity": "tls", "Sni": "edge.example", "Fingerprint": "chrome",
                 "ProtoExtra": '{"Flow":"","VlessEncryption":"none"}', "TransportExtra": '{"Host":"edge.example","Path":"/abc"}'},
    "it_hy2": {"IndexId": "3", "ConfigType": 7, "Remarks": "[Italy] 意大利稳定", "Address": "100.0.0.2", "Port": 40193, "Password": SECRET,
               "StreamSecurity": "tls", "AllowInsecure": "false", "Sni": "hy.example",
               "ProtoExtra": '{"SalamanderPass":"salt","Ports":"20000-30000"}'},
    "tw_anytls": {"IndexId": "4", "ConfigType": 11, "Remarks": "[TW] 台湾直连9", "Address": "100.0.0.3", "Port": 443, "Password": SECRET,
                  "StreamSecurity": "tls", "Sni": "any.example"},
    "id": {"IndexId": "5", "ConfigType": 7, "Remarks": "[Indonesia] 印尼中转", "Address": "100.0.0.4", "Port": 443, "Password": SECRET},
    "in": {"IndexId": "6", "ConfigType": 7, "Remarks": "[India] 印度中转", "Address": "100.0.0.5", "Port": 443, "Password": SECRET},
    "wireguard": {"IndexId": "7", "ConfigType": 9, "Remarks": "[Japan] wireguard", "Address": "100.0.0.6", "Port": 51820, "Password": SECRET},
    "xhttp": {"IndexId": "8", "ConfigType": 5, "Remarks": "[Japan] xhttp", "Address": "100.0.0.7", "Port": 443, "Password": SECRET, "Network": "xhttp"},
    "reality": {"IndexId": "9", "ConfigType": 5, "Remarks": "HK-01 解锁NF", "Address": "100.0.0.8", "Port": 443, "Password": SECRET,
                "StreamSecurity": "reality", "Sni": "www.apple.com", "PublicKey": "pubkey", "ShortId": "ab12", "Fingerprint": "chrome",
                "ProtoExtra": '{"Flow":"xtls-rprx-vision"}'},
    "trojan": {"IndexId": "10", "ConfigType": 6, "Remarks": "🇯🇵 Tokyo trojan", "Address": "100.0.0.9", "Port": 443, "Password": SECRET,
               "Network": "grpc", "StreamSecurity": "tls", "Sni": "tr.example", "TransportExtra": '{"Path":"svc"}'},
    "vmess": {"IndexId": "11", "ConfigType": 1, "Remarks": "[United States] vmess", "Address": "100.0.0.10", "Port": 80, "Id": SECRET,
              "AlterId": 0, "Security": "auto", "Network": "tcp"},
    "ss": {"IndexId": "12", "ConfigType": 3, "Remarks": "[Germany] ss", "Address": "100.0.0.11", "Port": 8388, "Password": SECRET,
           "Security": "aes-256-gcm"},
}


def _make_folder(root, active="2"):
    gui = root / "guiConfigs"
    gui.mkdir(parents=True)
    con = sqlite3.connect(gui / "guiNDB.db")
    con.execute(f"create table ProfileItem ({', '.join(COLUMNS)})")
    for row in ROWS.values():
        con.execute(f"insert into ProfileItem ({', '.join(row)}) values ({', '.join('?' * len(row))})", tuple(row.values()))
    con.commit()
    con.close()
    (gui / "guiNConfig.json").write_text(json.dumps({"IndexId": active}), encoding="utf-8-sig")
    return root


@pytest.fixture
def v2(tmp_path, monkeypatch):
    folder = _make_folder(tmp_path / "v2rayN")
    overrides = {
        ("VPN", "provider"): "v2rayn",
        ("VPN", "v2rayn"): {"path": str(folder)},
        ("VPN", "node"): "",
        ("VPN", "port"): 0,
    }
    for (section, key), value in overrides.items():
        config_manager.config.set_run_override(section, key, value)
    monkeypatch.setattr(manager, "_cores", {})
    monkeypatch.setattr(manager, "_failures", {})
    yield folder
    for section, key in overrides:
        config_manager.config.clear_run_override(section, key)
    for key in ("use_proxy", "proxy_scope"):
        config_manager.config.clear_run_override("REQUESTS", key)


def _set(key, value):
    config_manager.config.set_run_override("VPN", key, value)


def _nodes():
    return vpn.provider().load_nodes()


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("[Italy] 意大利中转", "IT"),
        ("[TW] 台湾直连9", "TW"),
        ("[Hong Kong] 香港2 [超高速]", "HK"),
        ("[Indonesia] 印尼稳定", "ID"),
        ("印度尼西亚 01", "ID"),
        ("印度 01", "IN"),
        ("HK-01 解锁NF", "HK"),
        ("JP02 IPLC", "JP"),
        ("🇯🇵 Tokyo", "JP"),
        ("[Korea] 韩国2稳定", "KR"),
        ("[United States] 中转9洛杉矶1", "US"),
        ("[United Kingdom] 英国稳定", "GB"),
        ("解锁NF CN2 GIA", None),
        ("HK CN2 GIA 01", "HK"),
    ],
)
def test_country_of_a_node_name(name, code):
    assert country_of(name) == code


@pytest.mark.parametrize(("text", "code"), [("it", "IT"), ("Italy", "IT"), ("ITA", "IT"), ("UK", "GB"), ("日本", "JP"), ("中转", None), ("", None)])
def test_country_typed_by_the_user(text, code):
    assert country_code(text) == code


def test_v2rayn_nodes_with_info_entries_active_node_and_unsupported_types(v2):
    nodes = {n.name: n for n in _nodes()}
    assert len(nodes) == len(ROWS)
    assert nodes["剩余流量：246.68 GB"].info and not nodes["剩余流量：246.68 GB"].usable
    assert nodes["[Italy] 意大利中转"].active and sum(n.active for n in nodes.values()) == 1
    assert nodes["[Japan] wireguard"].kind == "wireguard" and nodes["[Japan] wireguard"].proxy is None
    assert nodes["[Japan] xhttp"].proxy is None
    assert SECRET not in repr(list(nodes.values()))


def test_v2rayn_folder_accepts_the_db_file_and_explains_a_wrong_path(v2, tmp_path):
    assert V2RayNProvider({"path": str(v2 / "guiConfigs" / "guiNDB.db")}).folder() == str(v2)
    with pytest.raises(vpn.VpnError, match=r"\[VPN.v2rayn\] path is empty"):
        V2RayNProvider({}).folder()
    with pytest.raises(vpn.VpnError, match="not a v2rayN folder"):
        V2RayNProvider({"path": str(tmp_path)}).folder()


def test_an_unknown_provider_is_named(v2):
    _set("provider", "nordvpn")
    with pytest.raises(vpn.VpnError, match=r"Unknown \[VPN\] provider 'nordvpn' \(available: v2rayn\)"):
        vpn.provider()


@pytest.mark.parametrize(
    ("spec", "names"),
    [
        ("IT", {"[Italy] 意大利中转", "[Italy] 意大利稳定"}),
        ("italy", {"[Italy] 意大利中转", "[Italy] 意大利稳定"}),
        ("it, tw", {"[Italy] 意大利中转", "[Italy] 意大利稳定", "[TW] 台湾直连9"}),
        ("IN", {"[India] 印度中转"}),
        ("ID", {"[Indonesia] 印尼中转"}),
        ("中转", {"[Italy] 意大利中转", "[Indonesia] 印尼中转", "[India] 印度中转"}),
        ("JP", {"🇯🇵 Tokyo trojan"}),
        ("active", {"[Italy] 意大利中转"}),
    ],
)
def test_select_by_country_name_or_active(v2, spec, names):
    assert {n.name for n in vpn.select_nodes(_nodes(), spec)} == names


def test_select_explains_what_is_missing(v2):
    nodes = _nodes()
    with pytest.raises(vpn.VpnError, match=r"No VPN node matches 'XX' \(countries: .*IT.*\)"):
        vpn.select_nodes(nodes, "XX")
    with pytest.raises(vpn.VpnError, match="No VPN node matches '剩余'"):
        vpn.select_nodes(nodes, "剩余")  # info entries are never servers
    info_active = _make_folder(v2.parent / "other", active="1")
    with pytest.raises(vpn.VpnError, match="subscription info entry"):
        vpn.select_nodes(V2RayNProvider({"path": str(info_active)}).load_nodes(), "active")


def test_v2rayn_rows_become_mihomo_proxies():
    assert mihomo_proxy(ROWS["it_vless"]) == {
        "type": "vless", "server": "104.16.0.1", "port": 2083, "udp": True, "uuid": SECRET, "tls": True,
        "servername": "edge.example", "skip-cert-verify": False, "client-fingerprint": "chrome",
        "network": "ws", "ws-opts": {"path": "/abc", "headers": {"Host": "edge.example"}},
    }
    hy2 = mihomo_proxy(ROWS["it_hy2"])
    assert hy2["type"] == "hysteria2" and hy2["password"] == SECRET and hy2["sni"] == "hy.example"
    assert hy2["obfs"] == "salamander" and hy2["obfs-password"] == "salt" and hy2["ports"] == "20000-30000"
    anytls = mihomo_proxy(ROWS["tw_anytls"])
    assert anytls["type"] == "anytls" and anytls["sni"] == "any.example" and "tls" not in anytls
    reality = mihomo_proxy(ROWS["reality"])
    assert reality["flow"] == "xtls-rprx-vision" and reality["reality-opts"] == {"public-key": "pubkey", "short-id": "ab12"}
    trojan = mihomo_proxy(ROWS["trojan"])
    assert trojan["sni"] == "tr.example" and trojan["network"] == "grpc" and trojan["grpc-opts"] == {"grpc-service-name": "svc"}
    vmess = mihomo_proxy(ROWS["vmess"])
    assert vmess["uuid"] == SECRET and vmess["cipher"] == "auto" and vmess["alterId"] == 0 and "tls" not in vmess
    ss = mihomo_proxy(ROWS["ss"])
    assert ss["cipher"] == "aes-256-gcm" and ss["password"] == SECRET
    assert mihomo_proxy(ROWS["xhttp"]) is None and mihomo_proxy(ROWS["wireguard"]) is None


def test_the_mihomo_config_is_local_only_with_a_url_test_group(v2):
    nodes = vpn.select_nodes(_nodes(), "IT")
    config = mihomo.build_config(nodes, 12345, 23456, "s3cr3t")
    assert config["mixed-port"] == 12345 and config["bind-address"] == "127.0.0.1" and config["allow-lan"] is False
    assert config["external-controller"] == "127.0.0.1:23456" and config["secret"] == "s3cr3t"
    group = config["proxy-groups"][0]
    assert group["type"] == "url-test" and group["proxies"] == ["000 [Italy] 意大利中转", "001 [Italy] 意大利稳定"]
    assert [p["name"] for p in config["proxies"]] == group["proxies"]
    assert config["rules"] == [f"MATCH,{mihomo.GROUP}"]


def test_a_missing_mihomo_says_where_it_was_expected(monkeypatch, tmp_path):
    monkeypatch.setattr(mihomo.shutil, "which", lambda name: None)
    with pytest.raises(vpn.VpnError, match="mihomo not found: expected .*mihomo.exe"):
        mihomo.find_binary(str(tmp_path / "bin" / "mihomo" / "mihomo.exe"))


@pytest.mark.parametrize(
    ("scope", "scrap", "down"),
    [("scrap+down", True, True), ("scrap", True, False), ("down", False, True)],
)
def test_the_http_client_routes_through_the_vpn_within_the_proxy_scope(v2, monkeypatch, scope, scrap, down):
    url = "http://127.0.0.1:1"
    monkeypatch.setattr(vpn, "proxy_url", lambda: url)
    config_manager.config.set_run_override("REQUESTS", "use_proxy", False)
    config_manager.config.set_run_override("REQUESTS", "proxy_scope", scope)
    assert http_client._get_proxies() == ({"http": url, "https": url} if scrap else None)
    assert http_client.get_proxy_url() == (url if down else None)


def test_off_never_starts_a_core_and_a_failure_is_not_retried_at_once(v2, monkeypatch):
    calls = []

    def fail(source, spec):
        calls.append((source.name, spec))
        raise vpn.VpnError("boom")

    monkeypatch.setattr(manager, "_start", fail)
    for off in ("", "off", "None"):
        _set("node", off)
        assert vpn.proxy_url() is None and not vpn.enabled()
    _set("node", "IT")
    assert vpn.enabled()
    for _ in range(2):
        with pytest.raises(vpn.VpnError, match="boom"):
            vpn.proxy_url()
    assert calls == [("v2rayn", "IT")]


def test_the_cli_option_is_checked_before_the_run(v2):
    plan = RunPlan.from_args(Namespace(vpn=" IT "))
    assert plan.get("vpn") == "IT" and plan.problems() == []
    assert plan.to_argv() == ["--vpn", "IT"]
    assert RunPlan.from_args(Namespace(vpn="off")).problems() == []
    problems = RunPlan.from_args(Namespace(vpn="Atlantis")).problems()
    assert len(problems) == 1 and problems[0].startswith("--vpn: No VPN node matches 'Atlantis'")


def test_the_node_list_never_prints_credentials(v2, monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(manager, "console", Console(file=out, width=400, color_system=None))
    assert vpn.print_nodes() is True
    text = out.getvalue()
    assert "VPN v2rayN" in text and "[Italy] 意大利中转 (active)" in text and "剩余流量：246.68 GB" in text and "wireguard" in text
    assert SECRET not in text and "104.16.0.1" not in text and "salt" not in text


def test_a_console_without_unicode_gets_question_marks_not_an_error(v2, monkeypatch):
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(manager, "console", Console(file=out, width=400, color_system=None))
    assert vpn.print_nodes() is True
    text = out.buffer.getvalue().decode("cp1252")
    assert "[Italy] ????? (active)" in text


class _Process:
    """A core process that runs until ``alive`` is switched off."""

    def __init__(self, *_args, **_kwargs):
        self.alive, self.returncode = True, 1

    def poll(self):
        return None if self.alive else self.returncode

    def terminate(self):
        self.alive = False

    def wait(self, _timeout=None):
        return self.returncode


def test_a_failed_start_is_tried_again_after_a_while(v2, monkeypatch):
    """The GUI and the TUI run for days: a network that was down for a moment must not switch the VPN off until a restart."""
    clock = SimpleNamespace(now=1000.0)
    online = []

    def start(source, spec):
        if not online:
            raise vpn.VpnError("No node answered")
        return SimpleNamespace(url="http://127.0.0.1:7999", port=7999, running=True, process=None, workdir="")

    monkeypatch.setattr(manager, "_start", start)
    monkeypatch.setattr(manager.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(manager.atexit, "register", lambda *_args: None)
    monkeypatch.setattr(mihomo.shutil, "rmtree", lambda *_args, **_kwargs: None)
    _set("node", "IT")

    with pytest.raises(vpn.VpnError, match="No node answered"):
        vpn.proxy_url()
    online.append(True)
    clock.now += manager.FAILURE_RETRY - 1
    with pytest.raises(vpn.VpnError, match="No node answered"):
        vpn.proxy_url()
    clock.now += 2
    assert vpn.proxy_url() == "http://127.0.0.1:7999"
    assert manager._failures == {}


def test_a_core_that_exited_is_started_again_on_the_same_fixed_port(v2, monkeypatch, tmp_path):
    started = []

    def start(nodes, binary, port, workdir):
        core = mihomo.Core(port, 1, "secret", _Process(), str(tmp_path / f"core{len(started)}"), nodes[0].name, 10, 1)
        os.makedirs(core.workdir)
        started.append(core)
        return core

    monkeypatch.setattr(mihomo, "start", start)
    monkeypatch.setattr(mihomo, "find_binary", lambda *_candidates: "mihomo")
    monkeypatch.setattr(mihomo, "port_is_free", lambda _port: True)
    monkeypatch.setattr(manager, "console", Console(file=io.StringIO()))
    monkeypatch.setattr(manager.atexit, "register", lambda *_args: None)
    _set("node", "IT")
    _set("port", 7999)

    assert vpn.proxy_url() == vpn.proxy_url() == "http://127.0.0.1:7999"
    started[0].process.alive = False
    assert vpn.proxy_url() == "http://127.0.0.1:7999"
    assert len(started) == 2 and not os.path.exists(started[0].workdir) and os.path.isdir(started[1].workdir)


def test_a_core_that_cannot_run_leaves_no_credentials_behind(v2, tmp_path):
    broken = tmp_path / "mihomo.exe"
    workdir = tmp_path / "work"
    broken.write_bytes(b"not a program")
    with pytest.raises(vpn.VpnError, match="mihomo cannot be started"):
        mihomo.start(vpn.select_nodes(_nodes(), "IT"), str(broken), mihomo.free_port(), str(workdir))
    assert not workdir.exists()


@pytest.mark.parametrize("step", ["_wait_ready", "_health_check"])
def test_ctrl_c_while_the_core_starts_stops_it(v2, monkeypatch, tmp_path, step):
    processes = []

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(mihomo.subprocess, "Popen", lambda *args, **kwargs: processes.append(_Process()) or processes[-1])
    monkeypatch.setattr(mihomo, "_wait_ready", lambda *_args: None)
    monkeypatch.setattr(mihomo, step, interrupted)
    with pytest.raises(KeyboardInterrupt):
        mihomo.start(vpn.select_nodes(_nodes(), "IT"), sys.executable, 7999, str(tmp_path / "work"))
    assert not processes[0].alive and not (tmp_path / "work").exists()


def test_a_node_without_a_name_is_a_server(tmp_path, monkeypatch):
    nameless = {"IndexId": "20", "ConfigType": 7, "Remarks": "", "Address": "100.0.0.20", "Port": 443, "Password": SECRET}
    monkeypatch.setitem(ROWS, "nameless", nameless)
    nodes = V2RayNProvider({"path": str(_make_folder(tmp_path / "v2rayN", active="20"))}).load_nodes()
    node = next(n for n in nodes if n.id == "20")

    assert node.name == "100.0.0.20:443" and node.usable and not node.info
    assert vpn.select_nodes(nodes, "active") == [node]
    assert next(n for n in nodes if n.id == "1").info  # the traffic left still is not one
