# 29.11.26

import errno
import logging
import os
import shutil
import threading

logger = logging.getLogger(__name__)

CHECK_SECONDS = 5.0
_NO_SPACE_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
_WINDOWS_DISK_FULL = {112, 39, 1295}
_NO_SPACE_TEXTS = (
    "no space left on device",
    "not enough space on the disk",
    "disk full",
    "enospc",
    "disk quota exceeded",
    "quota exceeded",
)


def _existing_ancestor(path: str) -> str | None:
    """*path* itself or its nearest parent that exists (the temp folder may not be created yet)."""
    current = os.path.abspath(path)
    while current and not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return current or None


def _mount_point(path: str) -> str:
    """The mount point holding *path* (POSIX): ``/mnt/nas`` rather than the deep folder."""
    current = path
    while not os.path.ismount(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _within_time(fn, *args):
    """``fn(*args)``, or None when it raises or the volume takes longer than CHECK_SECONDS to answer."""
    result = [None]

    def run():
        try:
            result[0] = fn(*args)
        except Exception as exc:
            logger.debug(f"Free-space check skipped: {exc!r}")

    worker = threading.Thread(target=run, name="disk-space-check", daemon=True)
    worker.start()
    worker.join(CHECK_SECONDS)
    if worker.is_alive():
        logger.debug(f"Free-space check skipped: the volume did not answer in {CHECK_SECONDS:.0f}s")
        return None
    return result[0]


def free_bytes(path: str) -> int | None:
    """Free bytes on the volume holding *path* (what the current user may write: quotas included), or None."""
    try:
        target = _existing_ancestor(path)
        return shutil.disk_usage(target).free if target else None
    except OSError:
        return None


def same_volume(path_a: str, path_b: str) -> bool:
    """True when both paths live on the same volume (unknown counts as the same, the safe answer for a warning)."""
    try:
        a, b = _existing_ancestor(path_a), _existing_ancestor(path_b)
        if not a or not b:
            return True
        return os.stat(a).st_dev == os.stat(b).st_dev  # the volume serial number on Windows (a mapped drive = its UNC share)
    except OSError:
        return True


def format_bytes(nb: int) -> str:
    """Decimal size, the unit a file manager shows for a disk: 1.2 GB, 850 MB."""
    value = float(max(nb, 0))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def volume_label(path: str) -> str:
    """The drive (``C:\\``) or share (``\\\\nas\\video\\``) on Windows, the mount point (``/mnt/nas``) elsewhere."""
    target = _existing_ancestor(path) or os.path.abspath(path)
    drive = os.path.splitdrive(target)[0]
    if drive:
        return drive if drive.endswith(("\\", "/")) else f"{drive}\\"
    return _mount_point(target)


def _free_space_note(path: str) -> str | None:
    free = free_bytes(path)
    if free is None:
        return None
    return f"free space on {volume_label(path)}: {format_bytes(free)}"


def free_space_note(path: str) -> str | None:
    """``free space on D:\\: 1.2 GB`` for the volume holding *path*, or None when it can't be read in time."""
    return _within_time(_free_space_note, path)


def is_no_space_error(error) -> bool:
    """True when *error* (an exception or a tool's output text) says the disk is full or the quota is used up."""
    if error is None:
        return False
    if isinstance(error, OSError):
        if error.errno in _NO_SPACE_ERRNOS or getattr(error, "winerror", None) in _WINDOWS_DISK_FULL:
            return True
    if isinstance(error, bytes):
        error = error.decode("utf-8", errors="replace")
    text = str(error).lower()
    return any(marker in text for marker in _NO_SPACE_TEXTS)


def _low_disk_warning(streams, temp_dir: str, output_path: str, decrypt_after_download: bool) -> str | None:
    size = 0
    for stream in streams or []:
        if not getattr(stream, "selected", False) or getattr(stream, "is_external", False):
            continue
        if getattr(stream, "type", "") not in ("video", "audio"):
            continue
        size += int(getattr(stream, "estimated_size", 0) or stream.compute_estimated_size() or 0)
    if size <= 0:
        return None

    need_temp = size * (3 if decrypt_after_download else 2)
    problems = []
    free_temp = free_bytes(temp_dir)
    if free_temp is not None and free_temp < need_temp:
        problems.append(f"{volume_label(temp_dir)} has {format_bytes(free_temp)} free, the selected tracks need about {format_bytes(need_temp)}")

    out_dir = os.path.dirname(os.path.abspath(output_path)) if output_path else ""
    if out_dir and not same_volume(temp_dir, out_dir):
        free_out = free_bytes(out_dir)
        if free_out is not None and free_out < size:
            problems.append(f"output volume {volume_label(out_dir)} has {format_bytes(free_out)} free, the file needs about {format_bytes(size)}")

    return "Low disk space: " + "; ".join(problems) if problems else None


def low_disk_warning(streams, temp_dir: str, output_path: str, decrypt_after_download: bool) -> str | None:
    """The warning line when the temp (or output) volume can't hold the selected video/audio tracks, else None."""
    return _within_time(_low_disk_warning, streams, temp_dir, output_path, decrypt_after_download)
