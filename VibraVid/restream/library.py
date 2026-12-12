# 11.12.26

import logging
import os
import re
import shutil

from rich.console import Console

from VibraVid.core.muxing.helper.sub.convert import convert_subtitle, extract_vtt_from_wvtt_mp4
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.core.utils.audio_selection import language_code
from VibraVid.core.utils.language import language_variants, subtitle_flags
from VibraVid.core.utils.quality import stream_quality
from VibraVid.services._base.sidecars import Sidecars
from VibraVid.utils import config_manager
from VibraVid.utils.hooks import execute_hooks

from . import protection
from .items import RestreamError, StreamItem, output_root, setup_problem, write_atomic
from .session import direct_source, forget_session
from .tracks import collect_tracks

logger = logging.getLogger(__name__)
console = Console()

EXTENSION = ".strm"
SUBTITLE_FORMAT = "srt"
SUBTITLE_FLAGS = ("forced", "sdh", "cc", "hi", "default")
_QUALITY_TAG = re.compile(r" \[[^\[\]]+\]$")


def strm_path(output_path: str) -> str:
    """Where the ``.strm`` of *output_path* goes: the same place, or the same place under ``[RESTREAM] output``."""
    target = output_root()
    if target:
        library = os.path.abspath(config_manager.config.get("OUTPUT", "root_path", default="Video"))
        try:
            relative = os.path.relpath(os.path.abspath(output_path), library)
        except ValueError:  # on another Windows drive
            relative = ".."
        if relative.startswith(".."):
            relative = os.path.basename(output_path)
        output_path = os.path.join(target, relative)
    return os.path.splitext(output_path)[0] + EXTENSION


def add_manifest(downloader) -> str:
    """Add the title of an HLS/DASH downloader whose manifest is parsed; returns the path of its ``.strm``."""
    media_downloader = downloader.media_downloader
    collect_tracks(media_downloader, key=downloader.key)  # everything the player will need is there, and nothing is protected
    path = _write(downloader.output_path, "hls", _picked_by_hand(media_downloader) if context_tracker.manual_tracks else {})
    downloader._update_status("Saving subtitles ...")
    _save_subtitles(media_downloader, path)
    return path


def _picked_by_hand(media_downloader) -> dict:
    """The tracks chosen one by one, as the options that choose them again at every playback."""
    picked = [s for s in media_downloader.streams if s.selected and not s.is_external]
    languages = [language_code(s.resolved_language or s.language) for s in picked if s.type == "audio"]
    return {
        "quality": next((stream_quality(s) for s in picked if s.type == "video"), "") or None,
        "audio_filter": "|".join(dict.fromkeys(code for code in languages if code)) or None,
    }


def add_direct(output_path: str, url: str, headers: dict, key=None) -> str:
    """Add a title the site serves as one MP4 file."""
    protection.check_key(key)
    direct_source(url, headers)
    return _write(output_path, "mp4", {})


def finish(path: str, sidecar_target, download_id: str | None) -> None:
    """What a finished download also gets: sidecars, the entry in the history and the hooks."""
    Sidecars.write_for(path, sidecar_target)
    console.print(f"[green]Added to Jellyfin: [cyan]{path}")
    if download_id:
        download_tracker.complete_download(download_id, success=True, path=os.path.abspath(path))
    execute_hooks("post_run")


def _write(output_path: str, kind: str, choices: dict) -> str:
    request = {**context_tracker.strm, **choices}
    problem = setup_problem()
    if problem:
        raise RestreamError(problem, 422)

    path = strm_path(output_path)
    is_episode = request.get("season") is not None
    item = StreamItem(
        id=StreamItem.id_in(path) or StreamItem.new_id(),  # added again: the player keeps the address it knows
        site=request["site"],
        payload=request["payload"],
        season=str(context_tracker.season or 0) if is_episode else None,
        episode=str(context_tracker.episode or 0) if is_episode else None,
        quality=request.get("quality"),
        audio_filter=request.get("audio_filter"),
        kind=kind,
        title=os.path.splitext(os.path.basename(path))[0],
        strm_path=os.path.abspath(path),
    )
    item.save()
    forget_session(item.id)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    write_atomic(path, item.url + "\n")
    return path


def _save_subtitles(media_downloader, path: str) -> None:
    """Download only the chosen subtitles and put them next to the ``.strm``, with names the player understands. Without them the title still plays."""
    for stream in media_downloader.streams:
        if stream.type != "subtitle":
            stream.selected = False
            stream.dv_companion = False
            stream.extra_quality = ""
    media_downloader.external_audios = []
    media_downloader.other_tracks = []
    if not any(s.type == "subtitle" and s.selected for s in media_downloader.streams):
        return

    try:
        status = media_downloader.start_download(show_progress=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"restream: subtitles of {os.path.basename(path)} not saved: {exc}", exc_info=True)
        return

    taken: set[str] = set()
    for track in [*(status.get("subtitles") or []), *(status.get("external_subtitles") or [])]:
        source = _as_srt(track)
        if source:
            shutil.copyfile(source, _subtitle_path(path, track, taken))


def _as_srt(track: dict) -> str | None:
    path = track.get("path") or ""
    if not os.path.isfile(path) or not os.path.getsize(path):
        return None
    if track.get("is_wvtt_mp4"):
        path = extract_vtt_from_wvtt_mp4(path, os.path.splitext(path)[0] + ".vtt")
    converted = convert_subtitle(path, SUBTITLE_FORMAT) if path else None
    if not converted or not os.path.isfile(converted):
        logger.warning(f"restream: subtitle {track.get('language')} cannot be converted, skipped")
        return None
    return converted


def _subtitle_path(strm: str, track: dict, taken: set[str]) -> str:
    """``Title.it.forced.srt``: the language as two letters, the full one (``en-gb``) when another subtitle already has it."""
    language = str(track.get("language") or "und")
    variants = language_variants(language)
    flags = subtitle_flags(language, track)
    suffix = "".join(f".{flag}" for flag in SUBTITLE_FLAGS if flags.get(flag) or (flag != "default" and track.get(flag)))
    base = os.path.splitext(strm)[0]

    for tag in (variants["language_iso2"], variants["language_bcp47"], *(f"{variants['language_bcp47']}-{n}" for n in range(2, 20))):
        name = f"{base}.{tag or 'und'}{suffix}.{SUBTITLE_FORMAT}"
        if name not in taken:
            break
    taken.add(name)
    return name


def remove_strm(video_path: str) -> None:
    """The title was downloaded: drop its ``.strm`` (and the saved item), or the player would list it twice."""
    reference = strm_path(video_path)
    folder = os.path.dirname(reference) or "."
    wanted = _plain_stem(reference)

    try:
        names = [name for name in os.listdir(folder) if name.lower().endswith(EXTENSION) and _plain_stem(name) == wanted]
    except OSError:
        return
    for name in names:
        path = os.path.join(folder, name)
        item_id = StreamItem.id_in(path)
        if item_id is None:
            continue  # not one of ours
        try:
            os.remove(path)
        except OSError as exc:
            logger.warning(f"restream: cannot remove {path}: {exc}")
            continue
        StreamItem.forget(item_id)
        forget_session(item_id)
        logger.info(f"restream: {name} removed, the title is now downloaded")


def _plain_stem(path: str) -> str:
    """File name without extension and without the quality a download may add (``Title [1080p]``)."""
    return _QUALITY_TAG.sub("", os.path.splitext(os.path.basename(path))[0]).lower()
