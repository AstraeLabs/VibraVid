# 24.10.26

import importlib
import subprocess

import pytest

from VibraVid.setup import checker
from VibraVid.setup.binary_paths import BinaryPaths, is_genuine_binary, is_outdated_binary, reported_version
from VibraVid.utils.upload import update as updater

bp = importlib.import_module("VibraVid.setup.binary_paths")  # `VibraVid.setup.binary_paths` as an attribute is the BinaryPaths instance

VELORA_VERSION = '{"name": "Velora", "version": "2.2.0"}'
OLD_VELORA = '{"event":"version","name":"Velora","version":"2.1.0"}'
NEW_VELORA = '{"event":"version","name":"Velora","version":"2.10.0"}'


@pytest.fixture
def answer(monkeypatch):
    """Make every `--version` call print what ``answer.out`` holds, counting the calls."""
    class Answer:
        out = ""
        calls = 0

    a = Answer()

    def run(cmd, **kwargs):
        a.calls += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=a.out, stderr="")

    monkeypatch.setattr(bp.subprocess, "run", run)
    monkeypatch.setattr(bp, "_identity_cache", {})
    return a


def _binary(tmp_path, name="tool", data=b"x"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


@pytest.mark.parametrize(
    "tool, out, expected",
    [
        ("flux", "flux 0.9.3\n", True),
        ("flux", "flux version 2.3.0\n", False),  # Flux CD
        ("flux", "", False),
        ("velora", VELORA_VERSION, True),
        ("velora", "velora 2.2.0", False),
    ],
)
def test_the_version_output_decides(tmp_path, answer, tool, out, expected):
    answer.out = out

    assert is_genuine_binary(tool, _binary(tmp_path)) is expected


def test_a_tool_without_a_fingerprint_is_never_run(tmp_path, answer):
    assert is_genuine_binary("deno", _binary(tmp_path)) is True
    assert is_genuine_binary("flux", None) is True
    assert answer.calls == 0


def test_a_missing_file_is_not_genuine(tmp_path, answer):
    assert is_genuine_binary("flux", str(tmp_path / "missing")) is False
    assert answer.calls == 0


def test_a_binary_that_cannot_run_is_not_genuine(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "_identity_cache", {})

    def boom(*a, **k):
        raise OSError("exec format error")

    monkeypatch.setattr(bp.subprocess, "run", boom)

    assert is_genuine_binary("flux", _binary(tmp_path)) is False


def test_the_answer_is_cached_until_the_file_changes(tmp_path, answer):
    answer.out = "flux 0.9.3"
    path = _binary(tmp_path)

    assert is_genuine_binary("flux", path) and is_genuine_binary("flux", path)
    assert answer.calls == 1

    answer.out = "flux version 2.3.0"
    (tmp_path / "tool").write_bytes(b"a re-downloaded, different file")

    assert not is_genuine_binary("flux", path)
    assert answer.calls == 2


def test_a_look_alike_is_not_a_usable_binary(tmp_path, answer):
    answer.out = "flux version 2.3.0"
    look_alike = _binary(tmp_path, "flux")

    assert BinaryPaths._is_usable_file("flux", look_alike) is False


@pytest.mark.parametrize(
    "tool, out, version, outdated",
    [
        ("velora", OLD_VELORA, "2.1.0", True),
        ("velora", VELORA_VERSION, "2.2.0", False),
        ("velora", NEW_VELORA, "2.10.0", False),
        ("velora", '{"name": "Velora"}', None, False),  # no version to judge
        ("flux", "flux 0.1.0", "0.1.0", False),  # no minimum for flux
        ("flux", "flux version 2.3.0", None, False),  # Flux CD
    ],
)
def test_the_declared_version_tells_a_too_old_binary(tmp_path, answer, tool, out, version, outdated):
    answer.out = out
    path = _binary(tmp_path)

    assert reported_version(tool, path) == version
    assert is_outdated_binary(tool, path) is outdated


def test_tools_that_declare_nothing_are_never_run_for_their_version(tmp_path, answer):
    path = _binary(tmp_path)

    assert reported_version("ffmpeg", path) is None and not is_outdated_binary("ffmpeg", path)
    assert answer.calls == 0


def test_a_too_old_velora_in_path_is_ignored(tmp_path, answer, monkeypatch):
    path = _binary(tmp_path, "velora")
    monkeypatch.setattr(checker.shutil, "which", lambda name: path)

    answer.out = OLD_VELORA
    assert checker._which("velora", "velora") is None

    answer.out = VELORA_VERSION
    monkeypatch.setattr(bp, "_identity_cache", {})
    assert checker._which("velora", "velora") == path


@pytest.fixture
def managed(tmp_path, answer, monkeypatch):
    """A managed Velora whose record says 2.2.0, the published version; a download replaces it with the real 2.2.0."""
    paths = BinaryPaths()
    exe = "velora.exe" if paths.system == "windows" else "velora"
    downloads = []

    def download(tool, name):
        downloads.append(name)
        answer.out = VELORA_VERSION
        return _binary(tmp_path / "tools", name, b"the new build")

    (tmp_path / "tools").mkdir()
    _binary(tmp_path / "tools", exe)
    monkeypatch.setattr(paths, "get_binary_directory", lambda: str(tmp_path))
    monkeypatch.setattr(paths, "get_remote_tool_version", lambda tool: "2.2.0")
    monkeypatch.setattr(paths, "download_binary", download)
    monkeypatch.setattr(updater, "binary_paths", paths)
    paths.set_local_tool_version("velora", "2.2.0")
    return paths, exe, downloads


def test_an_old_velora_recorded_as_current_is_downloaded_again(managed, answer):
    paths, exe, downloads = managed
    answer.out = OLD_VELORA

    result = updater.check_binary_update("velora", ["velora"])

    assert downloads == [exe]
    assert result["updated"] and result["local"] == "2.1.0" and result["latest"] == "2.2.0"
    assert updater.check_binary_update("velora", ["velora"])["updated"] is False
    assert downloads == [exe]


def test_a_current_velora_is_left_alone_even_with_an_old_record(managed, answer):
    paths, _, downloads = managed
    answer.out = VELORA_VERSION
    paths.set_local_tool_version("velora", "2.1.0")

    assert updater.check_binary_update("velora", ["velora"])["updated"] is False
    assert downloads == []


def test_a_newer_velora_is_replaced_only_if_we_installed_it(managed, answer):
    paths, exe, downloads = managed
    answer.out = NEW_VELORA
    assert updater.check_binary_update("velora", ["velora"])["updated"] is False
    assert downloads == []

    paths.set_local_tool_version("velora", "2.10.0")  # ours: the published version was rolled back
    assert updater.check_binary_update("velora", ["velora"])["updated"] is True
    assert downloads == [exe]
