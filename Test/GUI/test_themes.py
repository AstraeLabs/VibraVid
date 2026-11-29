# 29.11.26
# ruff: noqa: E402

import ast
import io
import json
import os
import re
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUI_DIR = ROOT / "GUI"
for path in (ROOT, GUI_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django

django.setup()

import pytest
from django.core.management import call_command
from django.test import Client

from searchapp import themes

CSS = ".cn { --cn-hot: #06b6d4; }\n"
SEARCHAPP = GUI_DIR / "searchapp"


@pytest.fixture(scope="module")
def client():
    call_command("migrate", verbosity=0)
    return Client(HTTP_HOST="localhost")


@pytest.fixture
def themes_root(tmp_path, monkeypatch):
    """``Conf/themes`` in a scratch folder (not created: a fresh install has none), uploads allowed."""
    root = tmp_path / "Conf" / "themes"
    monkeypatch.setattr(themes, "themes_dir", lambda: root)
    monkeypatch.setenv("VIBRAVID_ALLOW_THEME_UPLOAD", "1")
    return root


def _manifest(theme_id="ocean", **extra):
    return json.dumps({"api": 1, "id": theme_id, "name": theme_id.title(), "css": "theme.css", **extra})


def _make_theme(root, theme_id="ocean", **extra):
    folder = root / theme_id
    (folder / "assets").mkdir(parents=True)
    (folder / "theme.json").write_text(_manifest(theme_id, **extra), encoding="utf-8")
    (folder / "theme.css").write_text(CSS, encoding="utf-8")
    (folder / "assets" / "bg.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    return folder


def _zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _tar_gz(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _upload(client, raw, name="theme.zip"):
    from django.core.files.uploadedfile import SimpleUploadedFile

    return client.post("/api/themes/upload/", {"theme_zip": SimpleUploadedFile(name, raw, content_type="application/zip")})


# --- a fresh install ------------------------------------------------------------------------------------------------------------
def test_fresh_install_is_classic_and_reading_creates_no_folder(client, themes_root):
    page = client.get("/settings/").content.decode()
    assert themes.active_id() == "classic"
    assert "/theme-assets/" not in page
    assert not themes_root.exists()  # rendering a page never writes to Conf


def test_classic_theme_css_is_an_empty_stylesheet(client, themes_root):
    response = client.get("/theme.css")
    assert response.status_code == 200 and response["Content-Type"].startswith("text/css")


# --- ids and paths from a request never leave the themes folder -----------------------------------------------------------------
@pytest.mark.parametrize("bad_id", ["../..", "..", "../victim", "/etc", "C:/Windows", "ocean/../..", "OCEAN/.."])
def test_activate_refuses_anything_but_an_installed_theme(client, themes_root, bad_id):
    _make_theme(themes_root)
    response = client.post("/api/themes/activate/", {"id": bad_id})
    assert response.status_code == 404
    assert response.json()["error"] == "Theme not installed."
    assert not (themes_root / ".active").exists()


@pytest.mark.parametrize("bad_id", ["../victim", "..", "../../victim", "/victim", "victim"])
def test_delete_never_removes_a_folder_outside_the_themes(client, themes_root, bad_id):
    _make_theme(themes_root)
    victim = themes_root.parent / "victim"
    victim.mkdir()
    response = client.post("/api/themes/delete/", {"id": bad_id})
    assert response.status_code == 404
    assert victim.is_dir() and (themes_root / "ocean").is_dir()


@pytest.mark.parametrize("bad_path", ["../theme.css", "../../Conf/login.toml", "assets/../../victim.css", "theme.json/../.."])
def test_asset_serves_only_files_of_the_theme(client, themes_root, bad_path):
    _make_theme(themes_root)
    (themes_root.parent / "victim.css").write_text("secret", encoding="utf-8")
    response = client.get(f"/theme-assets/ocean/{bad_path}")
    assert response.status_code == 404
    assert b"secret" not in response.content


def test_a_manifest_cannot_point_its_stylesheet_outside_the_theme(client, themes_root):
    _make_theme(themes_root, css="../../login.toml")
    (themes_root.parent / "login.toml").write_text("password = 'secret'", encoding="utf-8")
    assert themes.installed() == []
    (themes_root / ".active").write_text("ocean\n", encoding="utf-8")
    assert themes.active_id() == "classic"
    response = client.get("/theme.css", follow=True)
    assert b"secret" not in response.content


# --- normal use ------------------------------------------------------------------------------------------------------------------
def test_activate_switches_the_stylesheet_and_classic_switches_it_off(client, themes_root):
    _make_theme(themes_root)
    assert client.post("/api/themes/activate/", {"id": "Ocean"}).json() == {"success": True, "active": "ocean"}
    page = client.get("/settings/").content.decode()
    assert re.search(r'<link rel="stylesheet" href="/theme-assets/ocean/theme\.css\?v=\d+" />', page)
    redirect = client.get("/theme.css")
    assert redirect.status_code == 302 and redirect["Location"].startswith("/theme-assets/ocean/theme.css?v=")

    client.post("/api/themes/activate/", {"id": "classic"})
    assert "/theme-assets/" not in client.get("/settings/").content.decode()


def test_asset_headers_and_revalidation(client, themes_root):
    _make_theme(themes_root)
    response = client.get("/theme-assets/ocean/assets/bg.svg")
    assert response.status_code == 200
    assert response["Content-Type"] == "image/svg+xml"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in response["Content-Security-Policy"]
    again = client.get("/theme-assets/ocean/assets/bg.svg", HTTP_IF_NONE_MATCH=response["ETag"])
    assert again.status_code == 304


def test_delete_refuses_the_active_theme_and_classic(client, themes_root):
    _make_theme(themes_root)
    _make_theme(themes_root, "forest")
    themes.set_active("ocean")
    assert client.post("/api/themes/delete/", {"id": "ocean"}).status_code == 409
    assert client.post("/api/themes/delete/", {"id": "classic"}).status_code == 403
    assert client.post("/api/themes/delete/", {"id": "forest"}).json() == {"success": True, "deleted": "forest"}
    assert not (themes_root / "forest").exists()


def test_install_and_delete_need_the_switch(client, themes_root, monkeypatch):
    _make_theme(themes_root)
    monkeypatch.setenv("VIBRAVID_ALLOW_THEME_UPLOAD", "0")
    assert client.post("/api/themes/delete/", {"id": "ocean"}).status_code == 403
    assert _upload(client, _zip({"theme.json": _manifest(), "theme.css": CSS})).status_code == 403
    assert client.post("/api/themes/install/", {"url": "https://github.com/a/b"}).status_code == 403
    assert client.post("/api/themes/activate/", {"id": "ocean"}).status_code == 200  # switching never needs it


# --- installing ------------------------------------------------------------------------------------------------------------------
def test_zip_install_from_a_subfolder_leaves_junk_and_other_files_out(client, themes_root):
    raw = _zip({
        "ocean-theme/theme.json": _manifest(preview="preview.png"),
        "ocean-theme/theme.css": CSS,
        "ocean-theme/preview.png": b"\x89PNG",
        "ocean-theme/LICENSE": "MIT",
        "ocean-theme/.DS_Store": b"\0",
        "__MACOSX/ocean-theme/._theme.css": b"\0",
    })
    response = _upload(client, raw)
    assert response.json()["success"], response.json()
    installed = sorted(p.relative_to(themes_root).as_posix() for p in themes_root.rglob("*") if p.is_file())
    assert installed == ["ocean/preview.png", "ocean/theme.css", "ocean/theme.json"]
    assert themes.installed()[0]["has_preview"] is True


@pytest.mark.parametrize("name", ["../escape.css", "ocean/../../escape.css", "/abs.css"])
def test_zip_with_a_path_outside_the_theme_is_refused(client, themes_root, name):
    response = _upload(client, _zip({"theme.json": _manifest(), "theme.css": CSS, name: CSS}))
    assert response.status_code == 400
    assert not (themes_root.parent / "escape.css").exists()


def test_github_install_skips_license_and_dotfiles(client, themes_root, monkeypatch):
    raw = _tar_gz({
        "repo-main/theme.json": _manifest().encode(),
        "repo-main/theme.css": CSS.encode(),
        "repo-main/LICENSE": b"MIT",
        "repo-main/.github/workflows/ci.yml": b"on: push",
        "repo-main/.gitignore": b"*.zip",
    })
    seen = []
    monkeypatch.setattr(themes, "_download", lambda url: seen.append(url) or raw)
    response = client.post("/api/themes/install/", {"url": "https://github.com/user/repo/tree/main"})
    assert response.json()["success"], response.json()
    assert seen == ["https://codeload.github.com/user/repo/tar.gz/main"]
    assert sorted(p.name for p in (themes_root / "ocean").iterdir()) == ["theme.css", "theme.json"]


def test_github_archive_with_a_path_outside_the_theme_is_refused(client, themes_root, monkeypatch):
    raw = _tar_gz({"repo-main/theme.json": _manifest().encode(), "repo-main/theme.css": CSS.encode(), "repo-main/../../x.css": b"x"})
    monkeypatch.setattr(themes, "_download", lambda url: raw)
    response = client.post("/api/themes/install/", {"url": "https://github.com/user/repo"})
    assert response.status_code == 400 and response.json()["error"] == "The archive contains a path outside the theme."


@pytest.mark.parametrize("url", ["https://gitlab.com/a/b", "https://github.com/a", "file:///etc/passwd", "https://github.com/a/b/../c"])
def test_only_github_repository_links_are_accepted(client, themes_root, url):
    response = client.post("/api/themes/install/", {"url": url})
    assert response.status_code == 400
    assert response.json()["error"] == "Unrecognized GitHub link (https://github.com/user/repo)."


def test_errors_never_carry_a_server_path(client, themes_root):
    raw = _zip({"theme.json": "{not json", "theme.css": CSS})
    error = _upload(client, raw).json()["error"]
    assert error == "theme.json can't be read."
    assert str(themes_root.parent) not in error


# --- the page --------------------------------------------------------------------------------------------------------------------
def test_themes_panel_sits_in_the_page_content(client, themes_root):
    page = client.get("/settings/").content.decode()
    assert 'data-tab="themes"' in page
    assert page.index('data-panel="themes"') < page.index("</main>")
    assert page.lstrip().lower().startswith("<!doctype html>")


def test_panel_does_not_restyle_the_provider_drop_zone():
    panel = (SEARCHAPP / "templates" / "searchapp" / "_themes_panel.html").read_text(encoding="utf-8")
    assert not re.search(r"\.cn-drop\b[^{]*\{", panel)


def test_every_panel_message_has_an_italian_translation():
    catalog = json.loads((SEARCHAPP / "i18n" / "it.json").read_text(encoding="utf-8"))
    patterns = [re.compile("^" + re.sub(r"\\\{\w+\\\}", ".+?", re.escape(key)) + "$") for key in catalog if "{" in key]
    constants = {"MANIFEST_NAME": themes.MANIFEST_NAME, "BUILTIN_ID": themes.BUILTIN_ID}

    def text(node):
        if isinstance(node, ast.Constant):
            return node.value
        return "".join(v.value if isinstance(v, ast.Constant) else constants.get(ast.unparse(v.value), "7") for v in node.values)

    messages = []
    for source in (SEARCHAPP / "themes.py", SEARCHAPP / "views" / "themes_view.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "ThemeError":
                messages.append(text(node.args[0]))
    assert len(messages) > 20
    missing = [m for m in messages if m not in catalog and not any(p.match(m) for p in patterns)]
    assert missing == []
