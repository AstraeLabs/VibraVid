import importlib.machinery
from pathlib import Path

import pytest

from VibraVid.services._base import site_loader


def _make_bundle(tmp_path: Path, files: dict[str, list[str]]) -> Path:
    svc_dir = tmp_path / "netflix"
    for variant, names in files.items():
        vdir = svc_dir / variant
        vdir.mkdir(parents=True, exist_ok=True)
        for name in names:
            (vdir / name).write_bytes(b"bin")
    return svc_dir


@pytest.mark.parametrize(
    ("host", "suffixes", "expected_variant", "expected_file"),
    [
        # Linux Mint / Ubuntu x64 on Python 3.10, 3.12, 3.14 -> picks netflix_ubuntu/netflix.abi3.so (never netflix_macos!)
        (("linux", "x64"), [".cpython-312-x86_64-linux-gnu.so", ".abi3.so", ".so"], "netflix_ubuntu", "netflix.abi3.so"),
        (("linux", "x64"), [".cpython-310-x86_64-linux-gnu.so", ".abi3.so", ".so"], "netflix_ubuntu", "netflix.abi3.so"),
        (("linux", "x64"), [".cpython-314-x86_64-linux-gnu.so", ".abi3.so", ".so"], "netflix_ubuntu", "netflix.abi3.so"),
        # Linux ARM64 -> skips netflix_macos and netflix_ubuntu, picks netflix_ubuntu_arm
        (("linux", "arm"), [".cpython-312-aarch64-linux-gnu.so", ".abi3.so", ".so"], "netflix_ubuntu_arm", "netflix.abi3.so"),
        # macOS Apple Silicon & Intel -> both use universal2 netflix_macos/netflix.abi3.so
        (("macos", "arm"), [".cpython-312-darwin.so", ".abi3.so", ".so"], "netflix_macos", "netflix.abi3.so"),
        (("macos", "x64"), [".cpython-312-darwin.so", ".abi3.so", ".so"], "netflix_macos", "netflix.abi3.so"),
        # Windows x64 & ARM64 -> bare .pyd without cross-arch collision
        (("windows", "x64"), [".cp312-win_amd64.pyd", ".pyd"], "netflix_windows", "netflix.pyd"),
        (("windows", "arm"), [".cp312-win_arm64.pyd", ".pyd"], "netflix_windows_arm", "netflix.pyd"),
    ],
)
def test_untagged_abi3_variant_selection(monkeypatch, tmp_path, host, suffixes, expected_variant, expected_file):
    svc_dir = _make_bundle(
        tmp_path,
        {
            "netflix_macos": ["netflix.abi3.so"],
            "netflix_ubuntu": ["netflix.abi3.so"],
            "netflix_ubuntu_arm": ["netflix.abi3.so"],
            "netflix_windows": ["netflix.pyd"],
            "netflix_windows_arm": ["netflix.pyd"],
        },
    )
    monkeypatch.setattr(site_loader, "_host_os_arch", lambda: host)
    monkeypatch.setattr(importlib.machinery, "EXTENSION_SUFFIXES", suffixes)

    entry = site_loader.CompiledService("netflix", str(svc_dir)).find_entry()
    assert entry is not None
    p = Path(entry)
    assert p.parent.name == expected_variant
    assert p.name == expected_file


def test_legacy_tagged_bundle_still_supported(monkeypatch, tmp_path):
    svc_dir = _make_bundle(
        tmp_path,
        {
            "netflix_macos": ["netflix.cpython-313-darwin.so"],
            "netflix_ubuntu": ["netflix.cpython-313-x86_64-linux-gnu.so"],
            "netflix_windows": ["netflix.cp313-win_amd64.pyd"],
            "netflix_windows_arm": ["netflix.cp313-win_arm64.pyd"],
        },
    )
    monkeypatch.setattr(site_loader, "_host_os_arch", lambda: ("windows", "x64"))
    monkeypatch.setattr(importlib.machinery, "EXTENSION_SUFFIXES", [".cp313-win_amd64.pyd", ".pyd"])

    entry = site_loader.CompiledService("netflix", str(svc_dir)).find_entry()
    assert entry is not None
    assert Path(entry).parent.name == "netflix_windows"
    assert Path(entry).name == "netflix.cp313-win_amd64.pyd"


def test_wrong_os_only_returns_none(monkeypatch, tmp_path):
    svc_dir = _make_bundle(tmp_path, {"netflix_macos": ["netflix.abi3.so"]})
    monkeypatch.setattr(site_loader, "_host_os_arch", lambda: ("linux", "x64"))
    monkeypatch.setattr(importlib.machinery, "EXTENSION_SUFFIXES", [".cpython-312-x86_64-linux-gnu.so", ".abi3.so", ".so"])

    assert site_loader.CompiledService("netflix", str(svc_dir)).find_entry() is None
