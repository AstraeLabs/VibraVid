# 11.12.26

import json
import logging
import os
import re
import secrets
from dataclasses import asdict, dataclass, fields
from urllib.parse import urlsplit

from VibraVid.utils import config_manager

logger = logging.getLogger(__name__)

SECTION = "RESTREAM"
FOLDER = "restream"
ROUTE = "stream"
PLAYLIST = "play.m3u8"
DIRECT = "play.mp4"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_ID_RE = re.compile(r"[0-9a-f]{32}")


class RestreamError(RuntimeError):
    """Why a title cannot be added to the player or played: the message is meant for the user."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


def _setting(key: str, data_type: type, default):
    return config_manager.config.get(SECTION, key, data_type, default=default)


def enabled() -> bool:
    return bool(_setting("enabled", bool, False))


def base_url() -> str:
    return str(_setting("base_url", str, "") or "").strip().rstrip("/")


def output_root() -> str:
    """Folder of the ``.strm`` files when it is not the library of the downloads, else ``""``."""
    return str(_setting("output", str, "") or "").strip()


def setup_problem() -> str | None:
    """What is wrong in ``[RESTREAM]``, or None when a title can be added."""
    address = base_url()
    parts = urlsplit(address)

    if not enabled():
        return "Streaming to Jellyfin is off: set enabled = true in [RESTREAM] of config.toml."
    if not address:
        return "Set base_url in [RESTREAM] of config.toml to the address of VibraVid on your network, e.g. http://192.168.1.10:8000"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return f"base_url in [RESTREAM] is not a web address: {address}"
    if parts.hostname.lower() in LOCAL_HOSTS:
        return f"base_url in [RESTREAM] is {parts.hostname}, which Jellyfin and your devices cannot reach: use the network address of this computer, e.g. http://192.168.1.10:8000"
    return None


@dataclass
class StreamItem:
    """One title (film or episode) a ``.strm`` file points to: what is needed to ask the service for it again."""

    id: str
    site: str
    payload: dict
    season: str | None = None  # the site's own numbers; None for a film
    episode: str | None = None
    quality: str | None = None
    audio_filter: str | None = None
    kind: str = "hls"  # hls (a playlist made by VibraVid) | mp4 (the file as it is)
    title: str = ""
    strm_path: str = ""

    @staticmethod
    def new_id() -> str:
        return secrets.token_hex(16)

    @staticmethod
    def _path(item_id: str) -> str:
        if not _ID_RE.fullmatch(item_id or ""):
            raise RestreamError("unknown title", 404)
        return os.path.join(config_manager.conf_path, FOLDER, f"{item_id}.json")

    @property
    def url(self) -> str:
        return f"{base_url()}/{ROUTE}/{self.id}/{DIRECT if self.kind == 'mp4' else PLAYLIST}"

    def save(self) -> None:
        path = self._path(self.id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, json.dumps(asdict(self), ensure_ascii=False, indent=1))

    @classmethod
    def load(cls, item_id: str) -> "StreamItem":
        known = {f.name for f in fields(cls)}
        try:
            with open(cls._path(item_id), encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            raise RestreamError("unknown title", 404) from None
        except (OSError, ValueError) as exc:
            logger.error(f"restream: cannot read the saved title {item_id}: {exc}")
            raise RestreamError("the saved title cannot be read", 500) from exc
        return cls(**{k: v for k, v in data.items() if k in known})

    @classmethod
    def forget(cls, item_id: str) -> None:
        try:
            os.remove(cls._path(item_id))
        except (OSError, RestreamError):
            pass

    @staticmethod
    def id_in(strm_path: str) -> str | None:
        """Id of the title an existing ``.strm`` file points to (one written by VibraVid), else None."""
        try:
            with open(strm_path, encoding="utf-8") as handle:
                content = handle.read(4096)
        except (OSError, UnicodeDecodeError):
            return None
        match = re.search(rf"/{ROUTE}/({_ID_RE.pattern})/", content)
        return match.group(1) if match else None


def write_atomic(path: str, text: str) -> None:
    """Write via a temporary file: a player scanning the library never finds half of it."""
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(temporary, path)
