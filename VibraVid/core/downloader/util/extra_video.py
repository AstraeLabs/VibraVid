# 08.12.26

import logging
import os
import re
import shutil
from dataclasses import dataclass

from rich.console import Console

from VibraVid.core.muxing import retag_file
from VibraVid.core.muxing.helper.video import get_media_metadata
from VibraVid.core.muxing.helper.video.ts import convert_ts_to_mp4, is_mpegts_file
from VibraVid.core.muxing.merge import _maybe_tag_hevc_for_mkv, video_track_name
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.core.utils.quality import parse_quality_list
from VibraVid.setup import get_ffmpeg_path
from VibraVid.utils.system.proc import run_logged

console = Console()
logger = logging.getLogger(__name__)
_WORK_DIR = "extra_video"


@dataclass
class ExtraVideo:
    quality: str
    path: str


def requested_extra_videos() -> list[str]:
    """The qualities asked for this download: ``--extra-video`` on the command line, else the login.toml ``args`` of the service (``args = "--extra-video 1080p"``); an invalid value is logged and ignored."""
    raw = context_tracker.extra_video or (context_tracker.site_options or {}).get("extra_video") or ""
    try:
        return parse_quality_list(raw)
    except ValueError as exc:
        logger.warning(f"--extra-video ignored: {exc}")
        return []


def extra_output_path(main_path: str, main_quality: str, quality: str) -> str:
    """Where the *quality* copy of *main_path* goes: its name with *quality* in place of *main_quality* when the name carries it, else with ``" [quality]"`` appended."""
    directory, name = os.path.split(main_path)
    stem, ext = os.path.splitext(name)
    token = re.compile(rf"(?<!\w){re.escape(main_quality)}(?!\w)", re.IGNORECASE) if main_quality else None
    if token is not None and token.search(stem):
        return os.path.join(directory, token.sub(quality, stem, count=1) + ext)
    return os.path.join(directory, f"{stem} [{quality}]{ext}")


def remux_with_main(video_path: str, main_path: str, out_path: str, title: str) -> bool:
    """*out_path* = the video of *video_path* + every other track of *main_path* (audio, subtitles, attachments, cover) with its chapters and tags, all stream-copied."""
    cmd = [
        get_ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error",
        "-i", video_path, "-i", main_path,
        # -1:V drops the main video but keeps a cover picture, -1:d the chapter text tracks of an MP4
        "-map", "0:v:0", "-map", "1", "-map", "-1:V", "-map", "-1:d",
        "-map_metadata", "1", "-map_chapters", "1",
        # ffmpeg before 8 keeps the title of an MP4 track only as its handler name, like the audio and subtitles of merge.py
        "-c", "copy", "-metadata:s:v:0", f"title={title}", "-metadata:s:v:0", f"handler_name={title}",
    ]
    _maybe_tag_hevc_for_mkv(cmd, video_path, out_path, video_copied=True)
    cmd.append(out_path)

    proc = run_logged(cmd, "Extra video mux", log=logger, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        logger.error(f"extra_video: mux failed ({proc.returncode}): {(proc.stderr or '').strip()[-400:]}")
        return False
    return os.path.isfile(out_path) and os.path.getsize(out_path) > 0


class ExtraVideoOutputs:
    """The BaseDownloader part that saves the extra qualities, downloaded by velora with the other tracks of the main file."""

    _extra_videos: tuple = ()
    _extra_main_quality: str = ""

    def _save_extra_videos(self, main_file: str, status: dict) -> None:
        """Mux every extra quality of *status* with the tracks of *main_file*, in the temporary folder; ``_place_extra_videos`` moves them next to the main file. A failed copy never fails the main download."""
        downloaded = list((status or {}).get("extra_videos") or [])
        requested = requested_extra_videos()
        media_downloader = getattr(self, "media_downloader", None)
        failures = self._extra_video_failures(media_downloader)
        saved: list[ExtraVideo] = []
        self._extra_videos = ()
        if requested and media_downloader is not None and not getattr(media_downloader, "extra_video_qualities", ()):
            logger.info("extra_video: not available for this download (no single manifest)")
        for quality, reason in failures.items():
            logger.error(f"extra_video: {quality} not saved: {reason}")
            console.print(f"[yellow]The {quality} copy was not saved: {reason}")
        downloaded = [extra for extra in downloaded if extra["quality"] not in failures]
        if not downloaded or not os.path.isfile(main_file or ""):
            return

        self._extra_main_quality = get_media_metadata(main_file, with_bitrate=False).get("quality", "") or ""
        for extra in downloaded:
            try:
                copy = self._mux_extra_video(main_file, extra["quality"], extra["path"])
            except Exception as exc:
                logger.error(f"extra_video: {extra['quality']} failed: {exc}", exc_info=True)
                console.print(f"[yellow]The {extra['quality']} copy was not saved: {exc}")
                copy = None

            if copy is not None:
                saved.append(copy)
        self._extra_videos = tuple(saved)

    @staticmethod
    def _extra_video_failures(media_downloader) -> dict[str, str]:
        """Quality -> why its video cannot be used: still encrypted, or with missing segments where those fail a download too (the GUI)."""
        missing = getattr(media_downloader, "extra_video_missing", None) or {}
        failures = {quality: f"{count} segment(s) failed to download" for quality, count in missing.items()} if context_tracker.is_gui else {}
        return {**failures, **(getattr(media_downloader, "extra_video_failures", None) or {})}

    def _mux_extra_video(self, main_file: str, quality: str, video_path: str) -> ExtraVideo | None:
        work_dir = os.path.join(self.output_dir, _WORK_DIR)
        out_path = os.path.join(work_dir, f"{self.filename_base} [{quality}]{os.path.splitext(main_file)[1]}")
        if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
            console.print(f"[yellow]The {quality} copy was not saved: its video was not downloaded")
            return None

        if is_mpegts_file(video_path):
            fixed_path = f"{os.path.splitext(video_path)[0]}.fixed.mp4"
            if convert_ts_to_mp4(video_path, fixed_path):  # its timestamps start at 0 like the main file's
                video_path = fixed_path

        if self.download_id:
            download_tracker.update_status(self.download_id, f"Muxing {quality} copy ...")
        os.makedirs(work_dir, exist_ok=True)
        if not remux_with_main(video_path, main_file, out_path, video_track_name(video_path, quality=quality)):
            console.print(f"[yellow]The {quality} copy was not saved: the mux failed")
            return None
        return ExtraVideo(quality, out_path)

    def _place_extra_videos(self) -> None:
        """Move the extra copies next to the main file (after its dynamic rename), named after it."""
        for extra in self._extra_videos:
            target = extra_output_path(self.output_path, self._extra_main_quality, extra.quality)
            target = os.path.splitext(target)[0] + os.path.splitext(extra.path)[1]
            try:
                if os.path.exists(target):
                    os.remove(target)
                shutil.move(extra.path, target)  # a plain rename fails across filesystems (temp_root on another disk)
            except OSError as exc:
                logger.warning(f"extra_video: could not move the {extra.quality} copy: {exc}")
                console.print(f"[yellow]The {extra.quality} copy could not be moved to {target}: {exc}")
                continue

            retag_file(target)
            logger.info(f"extra_video: saved the {extra.quality} copy: {target}")
        self._extra_videos = ()
