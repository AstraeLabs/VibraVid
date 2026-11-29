# 29.11.26

"""Free-space preflight: one advisory line before the download, the free space on a "disk full" failure line."""

import errno
from collections import namedtuple
from types import SimpleNamespace

import pytest

from VibraVid.utils.system import disk_space

Usage = namedtuple("Usage", "total used free")
GB = 1_000_000_000


class FakeStream:
    def __init__(self, type_, size, selected=True, external=False):
        self.type = type_
        self.selected = selected
        self.is_external = external
        self.estimated_size = 0
        self._size = size

    def compute_estimated_size(self):
        return self._size


@pytest.fixture
def free(monkeypatch):
    """Set the free bytes per volume: a path starting with 'out' is the output volume, everything else the temp one."""

    def apply(temp_free, out_free=None):
        def usage(path):
            if out_free is not None and "out" in str(path):
                return Usage(0, 0, out_free)
            return Usage(0, 0, temp_free)

        monkeypatch.setattr(disk_space.shutil, "disk_usage", usage)
        monkeypatch.setattr(disk_space, "_existing_ancestor", lambda p: p)
        monkeypatch.setattr(disk_space, "same_volume", lambda a, b: out_free is None)

    return apply


def test_enough_space_gives_no_warning(free):
    free(10 * GB)
    streams = [FakeStream("video", 2 * GB), FakeStream("audio", GB // 10)]
    assert disk_space.low_disk_warning(streams, "tmp", "tmp/file.mkv", decrypt_after_download=False) is None


def test_clear_tracks_need_twice_their_size(free):
    free(3 * GB)
    warning = disk_space.low_disk_warning([FakeStream("video", 2 * GB)], "tmp", "tmp/f.mkv", decrypt_after_download=False)
    assert warning is not None
    assert "3.0 GB free" in warning and "4.0 GB" in warning


def test_decrypting_after_the_download_needs_a_third_copy(free):
    free(5 * GB)
    streams = [FakeStream("video", 2 * GB)]
    assert disk_space.low_disk_warning(streams, "tmp", "tmp/f.mkv", decrypt_after_download=False) is None
    assert "6.0 GB" in disk_space.low_disk_warning(streams, "tmp", "tmp/f.mkv", decrypt_after_download=True)


def test_only_selected_video_and_audio_count(free):
    free(1 * GB)
    streams = [
        FakeStream("video", 5 * GB, selected=False),
        FakeStream("audio", 5 * GB, external=True),
        FakeStream("subtitle", 5 * GB),
        FakeStream("video", GB // 4),
    ]
    assert disk_space.low_disk_warning(streams, "tmp", "tmp/f.mkv", decrypt_after_download=False) is None


def test_output_on_another_volume_needs_the_file_size(free):
    free(100 * GB, out_free=GB)
    warning = disk_space.low_disk_warning([FakeStream("video", 2 * GB)], "tmp", "out/f.mkv", decrypt_after_download=False)
    assert warning is not None and "output volume" in warning


def test_unknown_size_or_unreadable_volume_is_silent(free, monkeypatch):
    free(1)
    assert disk_space.low_disk_warning([FakeStream("video", 0)], "tmp", "tmp/f.mkv", False) is None

    def broken(path):
        raise OSError("no volume")

    monkeypatch.setattr(disk_space.shutil, "disk_usage", broken)
    assert disk_space.low_disk_warning([FakeStream("video", 5 * GB)], "tmp", "tmp/f.mkv", False) is None


def test_a_crash_in_the_estimate_never_raises():
    stream = SimpleNamespace(type="video", selected=True, is_external=False, estimated_size=0, compute_estimated_size=lambda: 1 / 0)
    assert disk_space.low_disk_warning([stream], "tmp", "tmp/f.mkv", False) is None


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        "av_interleaved_write_frame(): No space left on device",
        b"Error writing: There is not enough space on the disk.",
        OSError(getattr(errno, "EDQUOT", errno.ENOSPC), "Disk quota exceeded"),  # a NAS share with a user quota
        "flux: i/o error: Disk quota exceeded (os error 122)",
    ],
)
def test_no_space_errors_are_recognised(error):
    assert disk_space.is_no_space_error(error)


def test_other_errors_are_not_disk_full():
    assert not disk_space.is_no_space_error("Invalid data found when processing input")
    assert not disk_space.is_no_space_error(None)


def test_free_space_note_names_the_volume(tmp_path):
    note = disk_space.free_space_note(str(tmp_path / "not" / "created" / "yet"))
    assert note is not None and note.startswith("free space on ")


def test_format_bytes_is_decimal():
    assert disk_space.format_bytes(1_500_000_000) == "1.5 GB"
    assert disk_space.format_bytes(850_000_000) == "850.0 MB"
    assert disk_space.format_bytes(512) == "512 B"


def test_a_volume_that_does_not_answer_is_skipped_in_time(monkeypatch):
    """A NAS that is off makes Windows wait ~21 s per call: the check gives up after CHECK_SECONDS."""
    import threading
    import time

    release = threading.Event()
    monkeypatch.setattr(disk_space, "CHECK_SECONDS", 0.2)
    monkeypatch.setattr(disk_space, "free_bytes", lambda path: release.wait(5) and None)
    started = time.monotonic()
    try:
        assert disk_space.low_disk_warning([FakeStream("video", 10 * GB)], "tmp", "out/f.mkv", False) is None
        assert disk_space.free_space_note("tmp") is None
        assert time.monotonic() - started < 2
    finally:
        release.set()


def test_posix_label_is_the_mount_point(monkeypatch):
    monkeypatch.setattr(disk_space.os.path, "splitdrive", lambda p: ("", p))
    monkeypatch.setattr(disk_space, "_existing_ancestor", lambda p: "/mnt/nas/Video/Serie")
    monkeypatch.setattr(disk_space.os.path, "ismount", lambda p: p in ("/mnt/nas", "/"))
    monkeypatch.setattr(disk_space.os.path, "dirname", lambda p: p.rsplit("/", 1)[0] or "/")
    assert disk_space.volume_label("/mnt/nas/Video/Serie/Show/S01") == "/mnt/nas"


def test_windows_labels(monkeypatch):
    monkeypatch.setattr(disk_space, "_existing_ancestor", lambda p: p)
    monkeypatch.setattr(disk_space.os.path, "splitdrive", lambda p: (r"\\nas\video", r"\Serie") if p.startswith("\\\\") else ("D:", r"\Video"))
    assert disk_space.volume_label(r"\\nas\video\Serie") == "\\\\nas\\video\\"
    assert disk_space.volume_label(r"D:\Video") == "D:\\"
