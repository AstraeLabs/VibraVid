# 29.11.26

"""A failed external tool reads as one line: the tool, how it exited, the last lines it printed; never the keys."""

import pytest

from VibraVid.utils.system.tool_error import (
    ToolFailed,
    exit_text,
    format_tool_failure,
    redact_command,
    tool_name,
    tool_reason,
)

KEY = "0123456789abcdef0123456789abcdef:fedcba9876543210fedcba9876543210"
# Real outputs (ffmpeg 7 / mkvmerge v100 / flux on Windows and Linux, corrupt input files)
FFMPEG_CORRUPT = r"""[in#0 @ 000001604d216040] moov atom not found
[in#0 @ 000001604d215a80] Error opening input: Invalid data found when processing input
Error opening input file C:\Users\me\AppData\Local\Temp\vibravid\some long folder name\S01\garbage.mp4.
Error opening input files: Invalid data found when processing input
"""
FFMPEG_BAD_OUTPUT = r"""Input #0, lavfi, from 'anullsrc':
  Duration: N/A, start: 0.000000, bitrate: 705 kb/s
  Stream #0:0: Audio: pcm_u8, 44100 Hz, stereo, u8, 705 kb/s
[out#0/matroska @ 000001b251c260c0] Error opening output Q:\no\drive\o.mka: No such file or directory
Error opening output file Q:\no\drive\o.mka.
Error opening output files: No such file or directory
"""
MKVMERGE_CORRUPT = """mkvmerge v100.0 ('Do Hot Girls Like Chords') 64-bit
Error: The type of file '/home/me/.cache/vibravid/tmp/a very long temp folder name/garbage.mp4' could not be recognized.
"""


@pytest.mark.parametrize(
    ("code", "text"),
    [
        (1, "exit 1"),
        (0xC0000005, "exit 0xC0000005, access violation"),
        (-1073741819, "exit 0xC0000005, access violation"),  # the same NTSTATUS, signed
        (0xC0000999, "exit 0xC0000999"),
        (-9, "signal 9"),
        (4294967294, "exit -2"),  # ffmpeg on Windows: AVERROR(ENOENT), read unsigned by Python
        (3199971767, "exit -1094995529"),  # ffmpeg on Windows: AVERROR_INVALIDDATA, not a crash
        (183, "exit 183"),  # the same AVERROR on Linux (8 bits)
        (None, "no exit code"),
    ],
)
def test_exit_text(code, text):
    assert exit_text(code) == text


def test_reason_is_the_last_three_lines_of_stderr_without_ffmpeg_prefixes():
    stderr = "\n".join(
        [
            "ffmpeg version 7.1",
            "  built with gcc",
            "[mov,mp4,m4a @ 0x55d0c8a1b2c0] moov atom not found",
            "",
            "[in#0 @ 0000020a] Error opening input: Invalid data found when processing input",
            "Error opening input file video.mp4.",
        ]
    )
    assert tool_reason(stderr) == (
        "moov atom not found; Error opening input: Invalid data found when processing input; Error opening input file video.mp4."
    )


def test_stdout_is_used_only_when_stderr_is_empty():
    assert tool_reason("", "flux: no decryption key for KID") == "flux: no decryption key for KID"
    assert tool_reason(b"from stderr", "from stdout") == "from stderr"


def test_a_long_line_keeps_its_start_and_its_end():
    line = "Could not write " + "x" * 400 + " No space left on device"
    reason = tool_reason(line)
    assert reason.startswith("Could not write") and reason.endswith("No space left on device") and " ... " in reason


def test_profile_lines_are_dropped():
    assert tool_reason("real error\n[profile] transmux 12ms") == "real error"


def test_format_tool_failure():
    assert format_tool_failure("ffmpeg", 1, stderr="boom") == "ffmpeg failed (exit 1): boom"
    assert format_tool_failure("flux", 0xC0000005) == "flux failed (exit 0xC0000005, access violation)"


def test_last_lines_list_is_accepted():
    assert format_tool_failure("ffmpeg", 1, stderr=["a", "b"]) == "ffmpeg failed (exit 1): a; b"


def test_keys_never_reach_the_line_or_the_log():
    cmd = ["mp4decrypt", "--key", KEY, "in.mp4", "out.mp4"]
    error = ToolFailed("mp4decrypt", 1, cmd, stderr="ERROR: invalid key")
    assert KEY not in str(error)
    assert KEY not in error.log_line and "--key <redacted>" in error.log_line
    assert KEY not in redact_command(f"flux -i in.mp4 --keys {KEY}")
    assert KEY not in redact_command(["tool", f"--k={KEY}"])


def test_tool_name_from_a_path():
    assert tool_name([r"C:\bin\ffmpeg.exe", "-i", "x"]) == "ffmpeg"
    assert tool_name("/usr/bin/mkvmerge -o out.mkv") == "mkvmerge"



def test_real_ffmpeg_corrupt_input_keeps_the_cause_and_skips_the_summary():
    assert format_tool_failure("ffmpeg", 3199971767, stderr=FFMPEG_CORRUPT) == (
        "ffmpeg failed (exit -1094995529): moov atom not found; "
        "Error opening input: Invalid data found when processing input; "
        r"Error opening input file ...\S01\garbage.mp4."
    )


def test_real_ffmpeg_output_error_names_the_file_once():
    assert tool_reason(FFMPEG_BAD_OUTPUT) == r"Error opening output Q:\no\drive\o.mka: No such file or directory"


def test_real_mkvmerge_error_without_the_version_banner():
    assert format_tool_failure("mkvmerge", 2, stdout=MKVMERGE_CORRUPT) == (
        "mkvmerge failed (exit 2): Error: The type of file '.../a very long temp folder name/garbage.mp4' could not be recognized."
    )


def test_urls_are_not_shortened_like_paths():
    line = "Server returned 403 Forbidden (access denied) for https://cdn.example.com/a/very/long/path/that/goes/on/and/on/seg-1.m4s"
    assert tool_reason(line) == line


def test_only_banner_lines_are_kept_rather_than_nothing():
    assert tool_reason("mkvmerge v100.0 ('Do Hot Girls Like Chords') 64-bit") == "mkvmerge v100.0 ('Do Hot Girls Like Chords') 64-bit"


def test_ffmpeg_9_banner_and_forward_slash_windows_paths():
    stderr = (
        "ffmpeg version n9.0.2-28-g669f5ab083-20261015 Copyright (c) 2000-2026 the FFmpeg developers\n"
        "  built with gcc 15.2.0\n"
        "[concat @ 0000020a] Impossible to open 'C:/Users/me/AppData/Local/Temp/vibravid/a long name/S01/garbage.mp4'\n"
        "[in#0 @ 0000020b] Error opening input: Invalid data found when processing input\n"
    )
    assert tool_reason(stderr) == "Impossible to open '.../S01/garbage.mp4'; Error opening input: Invalid data found when processing input"


def test_ffmpeg_stats_lines_never_hide_the_cause():
    """Real ffmpeg 9 output (Linux) writing to a full disk: the progress and stats lines come after the cause."""
    stderr = (
        "[out#0/wav @ 0x6540324accc0] Error closing file: No space left on device\n"
        "[out#0/wav @ 0x6540324accc0] video:0KiB audio:2304KiB subtitle:0KiB other streams:0KiB global headers:0KiB muxing overhead: unknown\n"
        "size=    2048KiB time=00:00:26.79 bitrate= 626.1kbits/s speed=1.58e+03x elapsed=0:00:00.01    \n"
        "frame=  120 fps= 60 q=-1.0 size=    1024KiB time=00:00:04.00 bitrate=2097.2kbits/s speed=2x\n"
        "Conversion failed!\n"
    )
    assert format_tool_failure("ffmpeg", 228, stderr=stderr) == "ffmpeg failed (exit 228): Error closing file: No space left on device"


def test_ffmpeg_stopped_by_a_signal_says_so():
    assert tool_reason("size=N/A time=00:00:01.50 bitrate=N/A speed=1.49x\nExiting normally, received signal 15.") == (
        "Exiting normally, received signal 15."
    )
