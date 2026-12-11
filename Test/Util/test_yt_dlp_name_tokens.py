# 16.10.26

"""``YTDLPDownloader`` with a templated service name: media tokens must never reach yt-dlp's ``-o`` template."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from VibraVid.core.downloader import yt_dlp_downloader
from VibraVid.core.downloader._media_tokens import resolve_media_tokens
from VibraVid.core.downloader.yt_dlp_downloader import YTDLPDownloader
from VibraVid.utils import http_client
from VibraVid.vpn import VpnError

TEMPLATE = "Movie Title (2020) [%(quality)]"


def test_resolve_media_tokens_fills_known_values_and_drops_empty_ones():
    assert resolve_media_tokens(TEMPLATE, {"quality": "1080p"}) == "Movie Title (2020) [1080p]"
    assert resolve_media_tokens(TEMPLATE, {"quality": ""}) == "Movie Title (2020)"
    assert resolve_media_tokens("A [%(quality)] [%(language)]", {"quality": "720p"}) == "A [720p]"


def test_the_download_runs_under_the_clean_name(tmp_path):
    downloader = YTDLPDownloader(url="https://x", output_dir=str(tmp_path), filename=TEMPLATE)

    assert downloader.filename == "Movie Title (2020)"
    assert "%(quality)" not in downloader.filename


def test_a_dotted_title_is_not_cut_at_the_dot(tmp_path):
    downloader = YTDLPDownloader(url="https://x", output_dir=str(tmp_path), filename="Mr. Robot [%(quality)]")

    assert downloader.filename == "Mr. Robot"


def test_the_finished_file_is_renamed_from_its_probed_metadata(tmp_path, monkeypatch):
    downloaded = tmp_path / "Movie Title (2020).mp4"
    downloaded.write_bytes(b"x")
    monkeypatch.setattr(yt_dlp_downloader, "get_media_metadata", lambda path: {"quality": "1080p"})
    downloader = YTDLPDownloader(url="https://x", output_dir=str(tmp_path), filename=TEMPLATE)

    renamed = downloader._resolve_media_tokens(downloaded)

    assert renamed == tmp_path / "Movie Title (2020) [1080p].mp4"
    assert renamed.is_file() and not downloaded.exists()


def test_a_failed_probe_keeps_the_file_untouched(tmp_path, monkeypatch):
    downloaded = tmp_path / "Movie Title (2020).mp4"
    downloaded.write_bytes(b"x")

    def boom(path):
        raise RuntimeError("ffprobe missing")

    monkeypatch.setattr(yt_dlp_downloader, "get_media_metadata", boom)
    downloader = YTDLPDownloader(url="https://x", output_dir=str(tmp_path), filename=TEMPLATE)

    assert downloader._resolve_media_tokens(downloaded) == downloaded
    assert downloaded.is_file()


@pytest.mark.parametrize("filename", ["100% Wolf", "Plain Title"])
def test_a_literal_percent_is_escaped_in_the_output_template(tmp_path, monkeypatch, filename):
    captured = {}

    class _Popen:
        stdout = None
        returncode = 0

        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(yt_dlp_downloader, "get_yt_dlp_path", lambda: "yt-dlp")
    monkeypatch.setattr(yt_dlp_downloader.subprocess, "Popen", _Popen)
    YTDLPDownloader(url="https://x", output_dir=str(tmp_path), filename=filename).start()

    template = captured["cmd"][captured["cmd"].index("-o") + 1]
    assert template.endswith(".%(ext)s")
    assert Path(template[: -len(".%(ext)s")]).name == filename.replace("%", "%%")


class _Run:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_extract_info_returns_the_parsed_json_from_the_binary(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return _Run(stdout='{"title": "Mix", "entries": [{"id": "abc"}]}')

    monkeypatch.setattr(yt_dlp_downloader, "get_yt_dlp_path", lambda: "yt-dlp")
    monkeypatch.setattr(yt_dlp_downloader.subprocess, "run", fake_run)

    info = YTDLPDownloader.extract_info("ytsearch3:query")

    assert info == {"title": "Mix", "entries": [{"id": "abc"}]}
    assert seen["cmd"][-1] == "ytsearch3:query" and "--flat-playlist" in seen["cmd"]


@pytest.mark.parametrize("proc", [_Run(returncode=1, stderr="boom"), _Run(stdout="not json")])
def test_extract_info_is_none_on_failure_or_bad_output(monkeypatch, proc):
    monkeypatch.setattr(yt_dlp_downloader, "get_yt_dlp_path", lambda: "yt-dlp")
    monkeypatch.setattr(yt_dlp_downloader.subprocess, "run", lambda cmd, **kwargs: proc)

    assert YTDLPDownloader.extract_info("https://x") is None


def test_extract_info_is_none_without_the_binary(monkeypatch):
    monkeypatch.setattr(yt_dlp_downloader, "get_yt_dlp_path", lambda: None)

    assert YTDLPDownloader.extract_info("https://x") is None


# ── the proxy / VPN of the run: yt-dlp makes its own requests, so it must be told ──


@pytest.fixture
def yt_dlp_commands(monkeypatch):
    """The yt-dlp command lines that would run."""
    commands = []

    def popen(cmd, **_kwargs):
        commands.append(cmd)
        return SimpleNamespace(stdout=iter(()), returncode=1, wait=lambda timeout=None: 1)

    monkeypatch.setattr(yt_dlp_downloader, "get_yt_dlp_path", lambda: "yt-dlp")
    monkeypatch.setattr(yt_dlp_downloader.subprocess, "run", lambda cmd, **kwargs: commands.append(cmd) or _Run(stdout="{}"))
    monkeypatch.setattr(yt_dlp_downloader.subprocess, "Popen", popen)
    return commands


def _proxy_of(cmd):
    return cmd[cmd.index("--proxy") + 1] if "--proxy" in cmd else None


@pytest.mark.parametrize(
    ("scope", "lists_through", "downloads_through"),
    [("scrap+down", True, True), ("scrap", True, False), ("down", False, True)],
)
def test_yt_dlp_goes_through_the_vpn_within_the_proxy_scope(monkeypatch, tmp_path, yt_dlp_commands, scope, lists_through, downloads_through):
    url = "http://127.0.0.1:7999"
    monkeypatch.setattr(http_client.vpn, "proxy_url", lambda: url)
    monkeypatch.setattr(http_client, "_get_proxy_scope", lambda: scope)

    YTDLPDownloader.extract_info("ytsearch3:query")
    YTDLPDownloader(url="https://youtu.be/x", output_dir=str(tmp_path), filename="x").start()

    assert [_proxy_of(cmd) for cmd in yt_dlp_commands] == [url if lists_through else None, url if downloads_through else None]


def test_yt_dlp_never_runs_without_the_vpn_that_was_asked_for(monkeypatch, tmp_path, yt_dlp_commands, capsys):
    def down():
        raise VpnError("No node answered (2 tried)")

    monkeypatch.setattr(http_client.vpn, "proxy_url", down)
    monkeypatch.setattr(http_client, "_get_proxy_scope", lambda: "scrap+down")

    assert YTDLPDownloader.extract_info("ytsearch3:query") is None
    assert "No node answered (2 tried)" in capsys.readouterr().out
    assert YTDLPDownloader(url="https://youtu.be/x", output_dir=str(tmp_path), filename="x").start() == (None, False, "No node answered (2 tried)")
    assert yt_dlp_commands == []
