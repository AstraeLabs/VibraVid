# 29.11.26

"""GUI themes: CSS + images only, kept in ``Conf/themes/<id>/``.

They live in the configuration folder, so an image update leaves them alone, and a theme cannot override a template,
which is what keeps it working when the pages change.

    Conf/themes/<id>/
        theme.json      {"api", "id", "name", "version", "author", "description", "css", "preview"}
        theme.css
        assets/...

An id or a file path that comes from a request is never joined into a path: it only selects among the theme folders
and files that are on disk (``_theme_folders`` / ``_theme_files``).
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)

BUILTIN_ID = "classic"
BUILTIN_NAME = "VibraVid Classic"
MANIFEST_NAME = "theme.json"
STATE_NAME = ".active"
API_VERSION = 1
MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_ENTRIES = 400
MAX_SINGLE_FILE = 6 * 1024 * 1024
# What a theme may contain, with the type it is served as (fixed here, not guessed from the OS registry)
CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".json": "application/json",
    ".md": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico"}
# Archive entries that are not part of a theme and are left out instead of refusing the archive
_JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,39}")
_GITHUB_RE = re.compile(
    r"https?://(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?(?:/tree/(?P<ref>[A-Za-z0-9._/-]+))?/?"
)


def themes_dir() -> Path:
    return Path(config_manager.conf_path) / "themes"


def _clean_id(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _theme_folders() -> dict[str, Path]:
    """The theme folders on disk by id; symlinks and names that are not a valid id are left out."""
    base = themes_dir()
    if not base.is_dir():
        return {}
    folders: dict[str, Path] = {}
    for entry in sorted(os.listdir(base)):
        path = base / entry
        if _ID_RE.fullmatch(entry) and entry != BUILTIN_ID and not path.is_symlink() and path.is_dir():
            folders[entry] = path
    return folders


def _theme_folder(theme_id: object) -> Path:
    wanted = _clean_id(theme_id)
    folder = next((path for name, path in _theme_folders().items() if name == wanted), None)
    if folder is None:
        raise ThemeError("Theme not installed.", status=404)
    return folder


def _theme_files(folder: Path) -> dict[str, Path]:
    """The files a theme can serve, by their path inside the theme (``assets/bg.png``)."""
    root = folder.resolve()
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if len(files) >= MAX_ENTRIES:
            break
        if path.suffix.lower() not in CONTENT_TYPES or path.is_symlink() or not path.is_file():
            continue
        if root not in path.resolve().parents:  # reached through a linked folder that points outside the theme
            continue
        files[path.relative_to(root).as_posix()] = path
    return files


def _file_in_theme(folder: Path, name: str, suffixes: set[str]) -> str:
    """``name`` (from theme.json) as a relative path when it is a file of the theme with one of ``suffixes``, else ""."""
    name = name.replace("\\", "/").strip()
    parts = PurePosixPath(name).parts
    if not name or name.startswith("/") or ":" in name or ".." in parts:
        return ""
    root = folder.resolve()
    target = (root / name).resolve()
    if root not in target.parents or target.suffix.lower() not in suffixes or not target.is_file():
        return ""
    return target.relative_to(root).as_posix()


def read_manifest(folder: Path) -> dict:
    """The validated ``theme.json`` of ``folder``: an id that is valid and not reserved, and a stylesheet in the theme."""
    try:
        data = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ThemeError(f"{MANIFEST_NAME} is missing.") from exc
    except (OSError, ValueError) as exc:
        logger.warning("Theme manifest %s unreadable: %s", folder / MANIFEST_NAME, exc)
        raise ThemeError(f"{MANIFEST_NAME} can't be read.") from exc
    if not isinstance(data, dict):
        raise ThemeError(f"{MANIFEST_NAME} must be a JSON object.")

    theme_id = str(data.get("id") or folder.name).strip().lower()
    if not _ID_RE.fullmatch(theme_id):
        raise ThemeError("Invalid id: use a-z, 0-9, '-' or '_' (2-40 characters).")
    if theme_id == BUILTIN_ID:
        raise ThemeError(f"'{BUILTIN_ID}' is reserved for the built-in theme.")

    name = str(data.get("name") or "").strip()
    if not name:
        raise ThemeError("The 'name' field is missing.")

    try:
        api = int(data.get("api", API_VERSION))
    except (TypeError, ValueError) as exc:
        raise ThemeError("The 'api' field is not a number.") from exc
    if api > API_VERSION:
        raise ThemeError(f"This theme needs a newer VibraVid (theme api {api}, supported {API_VERSION}).")

    css = _file_in_theme(folder, str(data.get("css") or "theme.css"), {".css"})
    if not css:
        raise ThemeError("The stylesheet named in theme.json is missing from the theme.")
    preview = _file_in_theme(folder, str(data.get("preview") or ""), IMAGE_SUFFIXES)

    return {
        "id": theme_id,
        "name": name,
        "version": str(data.get("version") or "").strip(),
        "author": str(data.get("author") or "").strip(),
        "description": str(data.get("description") or "").strip(),
        "css": css,
        "preview": preview,
        "has_preview": bool(preview),
        "api": api,
    }


def classic() -> dict:
    return {
        "id": BUILTIN_ID,
        "name": BUILTIN_NAME,
        "version": "",
        "author": "",
        "description": "The stock look, no overrides. Always available.",
        "css": "",
        "preview": "",
        "has_preview": False,
        "api": API_VERSION,
    }


def installed() -> list[dict]:
    """The valid installed themes (a folder whose theme.json names another id is left out)."""
    found: list[dict] = []
    for theme_id, folder in _theme_folders().items():
        try:
            manifest = read_manifest(folder)
        except ThemeError as exc:
            logger.warning("Theme folder %s skipped: %s", folder.name, exc.message)
            continue
        if manifest["id"] != theme_id:
            logger.warning("Theme folder %s skipped: theme.json says id '%s'", folder.name, manifest["id"])
            continue
        found.append(manifest)
    return found


def active() -> dict:
    """The active theme; Classic when none was chosen or the chosen one is gone or broken."""
    try:
        chosen = (themes_dir() / STATE_NAME).read_text(encoding="utf-8").strip().lower()
    except OSError:
        return classic()
    folder = next((path for name, path in _theme_folders().items() if name == chosen), None)
    if folder is None:
        return classic()
    try:
        manifest = read_manifest(folder)
    except ThemeError as exc:
        logger.debug("Active theme %s unusable, showing Classic: %s", folder.name, exc.message)
        return classic()
    return manifest if manifest["id"] == folder.name else classic()


def active_id() -> str:
    return active()["id"]


def set_active(theme_id: object) -> str:
    """Make ``theme_id`` (an installed theme, or Classic) the active one and return its id."""
    chosen = BUILTIN_ID
    if _clean_id(theme_id) != BUILTIN_ID:
        folder = _theme_folder(theme_id)
        if read_manifest(folder)["id"] != folder.name:
            raise ThemeError("theme.json names another id than its folder.")
        chosen = folder.name
    base = themes_dir()
    base.mkdir(parents=True, exist_ok=True)
    (base / STATE_NAME).write_text(chosen + "\n", encoding="utf-8")
    return chosen


def active_stylesheet() -> tuple[str, str, str] | None:
    """(theme id, stylesheet path in the theme, version) of the active theme; None for Classic."""
    theme = active()
    if theme["id"] == BUILTIN_ID:
        return None
    try:
        version = str((themes_dir() / theme["id"] / theme["css"]).stat().st_mtime_ns)
    except OSError:
        return None
    return theme["id"], theme["css"], version


def asset(theme_id: object, relative: object) -> tuple[Path, str]:
    """A file of an installed theme (any theme, not only the active one: the panel shows every preview)."""
    folder = _theme_folder(theme_id)
    wanted = relative.replace("\\", "/") if isinstance(relative, str) else ""
    target = next((path for name, path in _theme_files(folder).items() if name == wanted), None)
    if target is None:
        raise ThemeError("File not found in the theme.", status=404)
    return target, CONTENT_TYPES[target.suffix.lower()]


def _wanted_entry(name: str, size: int) -> bool:
    """True for a theme file to extract, False for one to leave out (other types, OS junk); raises for an unsafe one."""
    path = PurePosixPath(name)
    if name.startswith("/") or "\\" in name or ":" in name or ".." in path.parts:
        raise ThemeError("The archive contains a path outside the theme.")
    if path.name.lower() in _JUNK_NAMES or path.name.startswith("._") or "__MACOSX" in path.parts:
        return False
    if any(part.startswith(".") for part in path.parts):  # .git/, .github/, .gitignore
        return False
    if path.suffix.lower() not in CONTENT_TYPES:
        return False
    if size > MAX_SINGLE_FILE:
        raise ThemeError(f"A file in the theme is larger than {MAX_SINGLE_FILE // (1024 * 1024)} MB.")
    return True


def _find_theme_root(root: Path) -> Path:
    if (root / MANIFEST_NAME).is_file():
        return root
    candidates = [path for path in root.iterdir() if path.is_dir() and (path / MANIFEST_NAME).is_file()]
    if len(candidates) == 1:
        return candidates[0]
    raise ThemeError(f"No {MANIFEST_NAME} found (neither in the root nor in a single subfolder).")


def _install_from_tree(root: Path) -> dict:
    source = _find_theme_root(root)
    manifest = read_manifest(source)
    if sum(1 for path in source.rglob("*") if path.is_file()) > MAX_ENTRIES:
        raise ThemeError(f"Too many files in the theme (max {MAX_ENTRIES}).")

    base = themes_dir()
    base.mkdir(parents=True, exist_ok=True)
    dest = base / manifest["id"]
    staging = base / f".staging-{manifest['id']}"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging)
    if dest.is_symlink():
        dest.unlink()
    elif dest.exists():
        shutil.rmtree(dest)
    staging.rename(dest)
    logger.info("Theme '%s' installed in %s", manifest["id"], dest)
    return read_manifest(dest)


def install_zip(raw: bytes) -> dict:
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise ThemeError(f"The archive is too large (max {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB).")
    with tempfile.TemporaryDirectory(prefix="vv_theme_zip_") as tmp:
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                members = [m for m in archive.infolist() if not m.is_dir()]
                if len(members) > MAX_ENTRIES:
                    raise ThemeError(f"Too many files in the theme (max {MAX_ENTRIES}).")
                for member in members:
                    if _wanted_entry(member.filename, member.file_size):
                        archive.extract(member, tmp)
        except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
            raise ThemeError("Not a valid ZIP archive.") from exc
        return _install_from_tree(Path(tmp))


def parse_github(url: object) -> tuple[str, str, str | None]:
    match = _GITHUB_RE.fullmatch(url.strip() if isinstance(url, str) else "")
    if not match:
        raise ThemeError("Unrecognized GitHub link (https://github.com/user/repo).")
    return match.group("owner"), match.group("repo"), match.group("ref")


def _download(url: str) -> bytes:
    """The body of ``url``, refused past MAX_ARCHIVE_BYTES without reading the rest."""
    from VibraVid.utils.http_client import create_client

    try:
        with create_client(timeout=60) as client:
            response = client.get(url, stream=True, timeout=60)
            try:
                if response.status_code != 200:
                    raise ThemeError(f"GitHub answered {response.status_code} (does the repository or branch exist?).")
                body = bytearray()
                for chunk in response.iter_content():
                    body.extend(chunk)
                    if len(body) > MAX_ARCHIVE_BYTES:
                        raise ThemeError(f"The repository is too large (max {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB compressed).")
            finally:
                response.close()
    except ThemeError:
        raise
    except Exception as exc:  # network, DNS, TLS
        logger.warning("Theme download from %s failed: %s", url, exc)
        raise ThemeError("Download from GitHub failed (see the log).") from exc
    return bytes(body)


def install_github(url: object) -> dict:
    owner, repo, ref = parse_github(url)
    raw = _download(f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref or 'HEAD'}")
    with tempfile.TemporaryDirectory(prefix="vv_theme_git_") as tmp:
        try:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
                members = [m for m in archive.getmembers() if m.isfile()]
                if len(members) > MAX_ENTRIES:
                    raise ThemeError(f"Too many files in the repository (max {MAX_ENTRIES}).")
                # GitHub puts everything under "<repo>-<ref>/": the check looks at what comes after it
                wanted = [m for m in members if _wanted_entry(m.name.split("/", 1)[-1], m.size)]
                for member in wanted:
                    if ".." in PurePosixPath(member.name).parts or member.name.startswith("/"):
                        raise ThemeError("The archive contains a path outside the theme.")
                if hasattr(tarfile, "data_filter"):
                    archive.extractall(tmp, members=wanted, filter="data")
                else:  # Python without extraction filters: the members are already plain files with safe names
                    archive.extractall(tmp, members=wanted)
        except (tarfile.TarError, OSError, EOFError) as exc:
            logger.warning("Theme archive from %s unusable: %s", url, exc)
            raise ThemeError("Not a valid GitHub archive.") from exc
        return _install_from_tree(Path(tmp))


def delete(theme_id: object) -> str:
    if _clean_id(theme_id) == BUILTIN_ID:
        raise ThemeError("Classic can't be deleted.", status=403)
    folder = _theme_folder(theme_id)
    if folder.name == active_id():
        raise ThemeError("This is the active theme: activate another one first.", status=409)
    if folder.resolve().parent != themes_dir().resolve():
        raise ThemeError("This theme is not in the themes folder.", status=403)
    shutil.rmtree(folder)
    logger.info("Theme '%s' deleted", folder.name)
    return folder.name


def starter_zip() -> bytes:
    """The starter theme as a ZIP, for whoever wants to make one."""
    base = Path(__file__).resolve().parent / "theme_starter"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(base.rglob("*")):
            if path.is_file():
                archive.write(path, Path("vibravid-theme-starter") / path.relative_to(base))
    return buffer.getvalue()


class ThemeError(ValueError):
    """A refusal shown in the panel as is: ``message`` never carries a server path or an exception text (the log does)."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
