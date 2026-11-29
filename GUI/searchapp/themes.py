"""Gestione temi della GUI (solo CSS + asset).

I temi vivono in ``<Conf>/themes/<id>/``: stanno nel volume di configurazione,
quindi sopravvivono a ogni aggiornamento dell'immagine e non toccano il codice.
Un tema non può sovrascrivere i template: è quello che lo rende a prova di update.

  <Conf>/themes/cyanglass/
      theme.json      {"id","name","version","author","description","css","preview","api"}
      theme.css
      assets/...
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import re
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)

BUILTIN_ID = "classic"
BUILTIN_NAME = "VibraVid Classic"
MANIFEST_NAME = "theme.json"
API_VERSION = 1

MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_ENTRIES = 400
MAX_SINGLE_FILE = 6 * 1024 * 1024

ALLOWED_SUFFIXES = {
    ".css", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".json", ".md", ".txt",
}

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
_GITHUB_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?(?:/tree/(?P<ref>[A-Za-z0-9._/-]+))?/?$"
)


class ThemeError(ValueError):
    """Errore con messaggio mostrabile nella UI (niente path o stack)."""


# ── posizione su disco ──────────────────────────────────────────────────────

def conf_dir() -> Path:
    return Path(config_manager.base_path or ".") / "Conf"


def themes_dir() -> Path:
    folder = conf_dir() / "themes"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _state_file() -> Path:
    return themes_dir() / ".active"


# ── manifest ────────────────────────────────────────────────────────────────

def read_manifest(folder: Path) -> dict:
    """Legge e valida ``theme.json``. L'id deve essere valido e non riservato."""
    path = folder / MANIFEST_NAME
    if not path.is_file():
        raise ThemeError(f"{MANIFEST_NAME} mancante")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ThemeError(f"{MANIFEST_NAME} non leggibile: {exc}") from exc
    if not isinstance(data, dict):
        raise ThemeError(f"{MANIFEST_NAME} deve essere un oggetto JSON")

    theme_id = str(data.get("id") or folder.name).strip().lower()
    if not _ID_RE.match(theme_id):
        raise ThemeError("id non valido: usa a-z, 0-9, '-' o '_' (2-40 caratteri)")
    if theme_id == BUILTIN_ID:
        raise ThemeError(f"'{BUILTIN_ID}' è riservato al tema di base")

    name = str(data.get("name") or "").strip()
    if not name:
        raise ThemeError("campo 'name' mancante")

    try:
        api = int(data.get("api", API_VERSION))
    except (TypeError, ValueError) as exc:
        raise ThemeError("campo 'api' non numerico") from exc
    if api > API_VERSION:
        raise ThemeError(f"tema per api {api}; questa versione supporta {API_VERSION}")

    css = str(data.get("css") or "theme.css").strip()
    if not (folder / css).is_file():
        raise ThemeError(f"foglio di stile '{css}' non trovato nel tema")

    return {
        "id": theme_id,
        "name": name,
        "version": str(data.get("version") or "").strip() or "0",
        "author": str(data.get("author") or "").strip(),
        "description": str(data.get("description") or "").strip(),
        "css": css,
        "preview": str(data.get("preview") or "").strip(),
        "api": api,
    }


def installed() -> list[dict]:
    """Temi validi presenti su disco (cartelle la cui id non corrisponde sono ignorate)."""
    found: list[dict] = []
    for folder in sorted(themes_dir().iterdir()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        try:
            manifest = read_manifest(folder)
        except ThemeError as exc:
            logger.warning("tema '%s' ignorato: %s", folder.name, exc)
            continue
        if manifest["id"] != folder.name.lower():
            logger.warning("tema '%s' ignorato: id '%s' diverso dalla cartella", folder.name, manifest["id"])
            continue
        preview = manifest["preview"]
        manifest["has_preview"] = bool(preview and (folder / preview).is_file())
        if not manifest["has_preview"]:
            manifest["preview"] = ""
        found.append(manifest)
    return found


# ── tema attivo ─────────────────────────────────────────────────────────────

def active_id() -> str:
    """Id del tema attivo; un tema sparito o rotto ricade su Classic."""
    try:
        value = _state_file().read_text(encoding="utf-8").strip().lower()
    except OSError:
        return BUILTIN_ID
    if not value or value == BUILTIN_ID:
        return BUILTIN_ID
    if not (themes_dir() / value).is_dir():
        logger.warning("tema attivo '%s' non trovato, uso Classic", value)
        return BUILTIN_ID
    return value


def active() -> dict:
    current = active_id()
    if current == BUILTIN_ID:
        return {"id": BUILTIN_ID, "name": BUILTIN_NAME, "version": "", "author": "", "description": "", "css": "", "preview": "", "api": API_VERSION}
    try:
        return read_manifest(themes_dir() / current)
    except ThemeError:
        return {"id": BUILTIN_ID, "name": BUILTIN_NAME, "version": "", "author": "", "description": "", "css": "", "preview": "", "api": API_VERSION}


def set_active(theme_id: str) -> str:
    theme_id = (theme_id or "").strip().lower()
    if theme_id != BUILTIN_ID and not (themes_dir() / theme_id).is_dir():
        raise ThemeError("tema non installato")
    _state_file().write_text(theme_id + "\n", encoding="utf-8")
    return theme_id


# ── servizio al browser ─────────────────────────────────────────────────────

def stylesheet() -> tuple[bytes, str]:
    """(css, token) del tema attivo. Classic = nessun override."""
    current = active()
    if current["id"] == BUILTIN_ID:
        return b"/* VibraVid Classic: nessun override */\n", "classic"
    folder = themes_dir() / current["id"]
    try:
        css = (folder / current["css"]).read_bytes()
        token = f"{current['id']}-{int((folder / current['css']).stat().st_mtime)}"
    except OSError:
        logger.exception("lettura css del tema %s fallita", current["id"])
        return b"", "error"
    return css, token


def asset(theme_id: str, relative: str) -> tuple[Path, str]:
    """File dentro la cartella di un tema (non solo quello attivo: serve alle anteprime)."""
    theme_id = (theme_id or "").strip().lower()
    if not _ID_RE.match(theme_id):
        raise ThemeError("tema non valido")
    root = (themes_dir() / theme_id).resolve()
    if not root.is_dir():
        raise ThemeError("tema non installato")
    target = (root / relative).resolve()
    if root not in target.parents:
        raise ThemeError("percorso non valido")
    if target.suffix.lower() not in ALLOWED_SUFFIXES or not target.is_file():
        raise ThemeError("asset non disponibile")
    return target, mimetypes.guess_type(target.name)[0] or "application/octet-stream"


# ── installazione ───────────────────────────────────────────────────────────

def _check_entry(name: str, size: int) -> None:
    if not name or name.startswith("/") or ".." in Path(name).parts or "\\" in name:
        raise ThemeError(f"percorso non valido nell'archivio: {name}")
    if Path(name).suffix.lower() not in ALLOWED_SUFFIXES and Path(name).name != MANIFEST_NAME:
        raise ThemeError(f"tipo di file non ammesso: {name}")
    if size > MAX_SINGLE_FILE:
        raise ThemeError(f"file troppo grande: {name}")


def _find_theme_root(root: Path) -> Path:
    if (root / MANIFEST_NAME).is_file():
        return root
    candidates = [p for p in root.iterdir() if p.is_dir() and (p / MANIFEST_NAME).is_file()]
    if len(candidates) == 1:
        return candidates[0]
    raise ThemeError(f"nessun {MANIFEST_NAME} trovato (né nella radice né in una sottocartella)")


def _install_from_tree(root: Path) -> dict:
    source = _find_theme_root(root)
    manifest = read_manifest(source)

    files = [p for p in source.rglob("*") if p.is_file()]
    if len(files) > MAX_ENTRIES:
        raise ThemeError(f"troppi file nel tema ({len(files)} > {MAX_ENTRIES})")
    for item in files:
        if item.suffix.lower() not in ALLOWED_SUFFIXES and item.name != MANIFEST_NAME:
            raise ThemeError(f"tipo di file non ammesso: {item.name}")

    dest = themes_dir() / manifest["id"]
    staging = themes_dir() / f".staging-{manifest['id']}"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging)
    if dest.exists():
        shutil.rmtree(dest)
    staging.rename(dest)
    logger.info("tema '%s' installato in %s", manifest["id"], dest)
    return read_manifest(dest)


def install_zip(raw: bytes) -> dict:
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise ThemeError("archivio troppo grande (max 10 MB)")
    with tempfile.TemporaryDirectory(prefix="vv_theme_zip_") as tmp:
        root = Path(tmp)
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                members = zf.infolist()
                if len(members) > MAX_ENTRIES:
                    raise ThemeError("archivio con troppi file")
                for member in members:
                    if member.is_dir():
                        continue
                    _check_entry(member.filename, member.file_size)
                try:  # py3.12+: blocca zip-slip e symlink
                    zf.extractall(root, filter="data")
                except TypeError:
                    zf.extractall(root)
        except zipfile.BadZipFile as exc:
            raise ThemeError("ZIP non valido o corrotto") from exc
        return _install_from_tree(root)


def parse_github(url: str) -> tuple[str, str, str | None]:
    match = _GITHUB_RE.match((url or "").strip())
    if not match:
        raise ThemeError("link GitHub non riconosciuto (https://github.com/utente/repo)")
    return match.group("owner"), match.group("repo"), match.group("ref")


def install_github(url: str) -> dict:
    from VibraVid.utils.http_client import create_client

    owner, repo, ref = parse_github(url)
    tarball = f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref or 'HEAD'}"
    try:
        with create_client() as client:
            response = client.get(tarball, timeout=60)
    except Exception as exc:  # rete, DNS, TLS
        raise ThemeError(f"download da GitHub fallito: {exc}") from exc
    if response.status_code != 200:
        raise ThemeError(f"GitHub ha risposto {response.status_code} (repo o branch inesistente?)")
    if len(response.content) > MAX_ARCHIVE_BYTES:
        raise ThemeError("repo troppo grande (max 10 MB compressi)")

    with tempfile.TemporaryDirectory(prefix="vv_theme_git_") as tmp:
        root = Path(tmp)
        try:
            with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as tar:
                members = tar.getmembers()
                if len(members) > MAX_ENTRIES:
                    raise ThemeError("archivio con troppi file")
                safe = []
                for member in members:
                    if not member.isfile():
                        continue
                    _check_entry(member.name.split("/", 1)[-1], member.size)
                    safe.append(member)
                tar.extractall(root, members=safe, filter="data")
        except (tarfile.TarError, OSError) as exc:
            raise ThemeError(f"archivio GitHub non valido: {exc}") from exc
        return _install_from_tree(root)


def delete(theme_id: str) -> None:
    theme_id = (theme_id or "").strip().lower()
    if theme_id == BUILTIN_ID:
        raise ThemeError("Classic non si può eliminare")
    if theme_id == active_id():
        raise ThemeError("è il tema attivo: attiva un altro tema prima di eliminarlo")
    folder = themes_dir() / theme_id
    if not folder.is_dir():
        raise ThemeError("tema non trovato")
    shutil.rmtree(folder)
    logger.info("tema '%s' eliminato", theme_id)


def starter_zip() -> bytes:
    """ZIP del tema di esempio, per chi vuole crearne uno."""
    base = Path(__file__).resolve().parent / "theme_starter"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(base.rglob("*")):
            if path.is_file():
                zf.write(path, Path("vibravid-theme-starter") / path.relative_to(base))
    return buffer.getvalue()
