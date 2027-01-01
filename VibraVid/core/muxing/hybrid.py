# 16.04.24

import asyncio
import json
import logging
import math
import re
from collections.abc import Iterable
from fractions import Fraction
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from VibraVid.core.decryptor._subprocess_runner import run_with_progress
from VibraVid.core.muxing.capture import capture_ffmpeg_real_time
from VibraVid.core.muxing.helper._ffprobe_cache import ffprobe_cached
from VibraVid.core.muxing.helper.audio.probe import get_video_duration
from VibraVid.core.muxing.helper.info import Mediainfo
from VibraVid.core.muxing.helper.video import get_media_metadata, is_mpegts_file
from VibraVid.core.muxing.merge import (
    _mkvmerge_add_track,
    _mkvmerge_lang_flag,
    default_audio_language,
    mkvmerge_chapters_args,
    mkvmerge_subtitle_args,
    prepare_chapters,
    video_track_name,
)
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.language import track_title_and_iso_lang
from VibraVid.setup import get_dovi_tool_path, get_ffmpeg_path, get_ffprobe_path, get_mkvmerge_path
from VibraVid.utils import config_manager, os_manager
from VibraVid.utils.system.proc import run_logged
from VibraVid.utils.system.tool_error import format_tool_failure, tool_name

console = Console()


logger = logging.getLogger(__name__)
CLEANUP_TMP = config_manager.config.get_bool("DOWNLOAD", "cleanup_tmp_folder")


def _run_command(cmd: list[str], description: str) -> bool:
    result = run_logged(
        cmd, description, log=logger,
        capture_output=True, text=True, check=False, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        line = format_tool_failure(tool_name(cmd), result.returncode, getattr(result, 'stdout', None), getattr(result, 'stderr', None))
        logger.error(f"{description}: {line}")
        console.print(f"[red]{description}: {escape(line)}")
        return False
    return True


def _video_timing(file_path: Path) -> tuple[int | None, str | None]:
    """Read source video timing before conversion to raw HEVC drops its timestamps and frame rate."""
    result = run_logged(
        [
            get_ffprobe_path(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=start_time,avg_frame_rate,r_frame_rate",
            "-of",
            "json",
            str(file_path),
        ],
        "ffprobe hybrid video timing",
        log=logger,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        logger.warning(f"Could not read video start time from {file_path}: {(result.stderr or '').strip()}")
        return None, None

    try:
        streams = json.loads(result.stdout or "{}").get("streams") or []
        stream = streams[0]
    except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning(f"Could not parse video timing from {file_path}: {exc}")
        return None, None

    start_time_ms = None
    try:
        start_time = float(stream["start_time"])
        if math.isfinite(start_time):
            start_time_ms = round(start_time * 1000)
        else:
            logger.warning(f"Invalid video start time from {file_path}: {start_time}")
    except (KeyError, TypeError, ValueError):
        logger.warning(f"Video start time unavailable from {file_path}")

    frame_rate = None
    for rate_key in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = Fraction(stream[rate_key])
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if rate > 0:
            frame_rate = f"{rate.numerator}/{rate.denominator}fps"
            break

    if frame_rate is None:
        logger.warning(f"Video frame rate unavailable from {file_path}")
    return start_time_ms, frame_rate


def _probe_dv_profile(file_path: Path) -> int | None:
    """Read Dolby Vision profile (e.g. 5, 7, 8) directly from ffprobe side data before running dovi_tool."""
    try:
        result = run_logged(
            [
                get_ffprobe_path(),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream_side_data=dv_profile",
                "-of",
                "json",
                str(file_path),
            ],
            "ffprobe hybrid DV profile",
            log=logger,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout or "{}")
        for stream in data.get("streams") or []:
            for sd in stream.get("side_data_list") or []:
                prof = sd.get("dv_profile")
                if prof is not None and str(prof).isdigit():
                    return int(prof)
    except Exception as exc:
        logger.debug(f"Could not read DV profile via ffprobe for {file_path}: {exc}")
    return None


def _rpu_profile(dovi_tool: str, rpu_file: Path) -> int | None:
    """Return the Dolby Vision profile of an extracted RPU (via ``dovi_tool info -s``), or None."""
    try:
        result = run_logged(
            [dovi_tool, "info", "-i", str(rpu_file), "-s"],
            "dovi_tool info (RPU profile)", log=logger,
            capture_output=True, text=True, check=False, encoding="utf-8", errors="replace",
        )
        m = re.search(r"Profile:\s*(\d+)", result.stdout or "")
        if m is None:
            logger.error(f"Could not parse RPU profile from dovi_tool info output:\n{result.stdout}")
        return int(m.group(1)) if m else None
    except Exception as exc:
        logger.warning(f"Could not determine RPU profile: {exc}")
        return None


def _run_progress_command(
    cmd: list[str], label: str, input_path: Path, output_path: Path, accept_warnings: bool = False
) -> bool:
    result = run_with_progress(cmd, label, str(input_path), str(output_path))
    if isinstance(result, tuple):
        ok = bool(result[0])
        stderr = result[1] if len(result) > 1 else ""
        if not ok and accept_warnings and output_path.exists() and output_path.stat().st_size > 0:
            if stderr:
                logger.warning(f"{label} exited with warnings: {stderr[:800]}")
            return True
        if not ok and stderr:
            logger.error(f"{label} failed: {stderr[:800]}")
        return ok
    return bool(result)


@ffprobe_cached
def probe_media_file(file_path: str) -> dict[str, Any]:
    """Probe a media file and return rich metadata for hybrid decisions."""
    probe: dict[str, Any] = {}
    if not file_path:
        return probe

    file_obj = Path(file_path)
    if not file_obj.exists():
        return probe

    try:
        simple_probe = get_media_metadata(str(file_obj))
        if isinstance(simple_probe, dict):
            probe.update(simple_probe)
    except Exception as exc:
        logger.debug(f"Hybrid metadata probe failed for {file_obj}: {exc}")

    try:
        ffprobe_path = get_ffprobe_path()
        stream_info = asyncio.run(Mediainfo.from_file_async(ffprobe_path, str(file_obj)))
    except Exception as exc:
        logger.debug(f"Hybrid stream probe failed for {file_obj}: {exc}")
        return probe
    finally:
        try:
            import signal as _signal

            _signal.set_wakeup_fd(-1)
        except Exception:
            pass

    video_stream = next((item for item in stream_info if item.type.lower() == "video"), None)
    if video_stream:
        probe.update(
            {
                "resolution": video_stream.resolution,
                "bitrate": video_stream.bitrate,
                "fps": video_stream.fps,
                "base_info": video_stream.base_info,
                "hdr": video_stream.hdr,
                "dolby_vision": video_stream.dolby_vision,
            }
        )

    return probe


def _ffmpeg_annexb(cmd: list[str], input_path: Path, label: str) -> bool:
    duration = get_video_duration(str(input_path))
    result = capture_ffmpeg_real_time(cmd, label, duration)
    if context_tracker.should_print:
        print()
    return result.get("exit_code", -1) == 0


def _to_annexb(input_path: Path, output_path: Path) -> bool:
    cmd = [
        get_ffmpeg_path(),
        "-y",
        "-i",
        str(input_path),
        "-c:v",
        "copy",
        "-bsf:v",
        "hevc_mp4toannexb",
        str(output_path),
    ]
    return _ffmpeg_annexb(cmd, input_path, "[yellow]FFMPEG[/yellow] [cyan]Annex-B[/cyan]")


def _to_annexb_hdr10(input_path: Path, output_path: Path) -> bool:
    """Convert HDR10 MP4 to Annex-B patching VUI to BT.2020/PQ.

    Streaming services often encode HEVC with bt709 in the VUI even for HDR10 content
    (actual HDR metadata lives in SEI NALs). hevc_metadata BSF patches the VUI so
    downstream tools (mkvmerge, ffprobe) read correct colour info from the bitstream."""
    cmd = [
        get_ffmpeg_path(),
        "-y",
        "-i",
        str(input_path),
        "-c:v",
        "copy",
        "-bsf:v",
        "hevc_mp4toannexb,hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9",
        str(output_path),
    ]
    return _ffmpeg_annexb(cmd, input_path, "[yellow]FFMPEG[/yellow] [cyan]HDR10 -> Annex-B \\[BT.2020 PQ][/cyan]")


def _dv_mp4_to_annexb(input_path: Path, output_path: Path) -> bool:
    """Convert a dvh1/dvhe MP4 to HEVC Annex-B in a single ffmpeg pass.

    ffmpeg 6.1.x maps the dvh1/dvhe FourCC to codec ID dvvideo (24), which
    hevc_mp4toannexb rejects. Forcing the input codec to hevc overrides this
    mapping so the BSF runs correctly. RPU SEI NAL units are preserved."""
    cmd = [
        get_ffmpeg_path(),
        "-y",
        "-codec:v",
        "hevc",
        "-i",
        str(input_path),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-bsf:v",
        "hevc_mp4toannexb",
        str(output_path),
    ]
    return _ffmpeg_annexb(cmd, input_path, "[yellow]FFMPEG[/yellow] [cyan]DV -> Annex-B[/cyan]")


def _strip_enca(input_path: Path, output_path: Path) -> bool:
    """Re-mux an audio track through ffmpeg"""

    def _run(force_ts: bool) -> bool:
        logger.info(f"Stripping potential enca wrapper from {input_path.name} {'(forcing mpegts)' if force_ts else ''}")
        cmd = [get_ffmpeg_path(), "-y"]
        if force_ts:
            cmd += ["-f", "mpegts"]
        cmd += ["-i", str(input_path), "-map", "0:a", "-c:a", "copy", str(output_path)]
        return _run_command(cmd, f"ffmpeg strip-enca {input_path.name}{' (mpegts)' if force_ts else ''}")

    if _run(is_mpegts_file(str(input_path))):
        logger.info(f"Strip-enca successful for {input_path.name}")
        return True

    return _run(True)


def _select_hybrid_video(video_track, other_videos):
    base_path = str(video_track.get("path") or "").strip()
    if not base_path:
        return None

    other_list = list(other_videos)
    if not other_list:
        return None

    base_probe = video_track.get("probe") or probe_media_file(base_path)

    # Case A: base is HDR10, look for a DV companion track
    if base_probe.get("hdr") and not base_probe.get("dolby_vision"):
        for candidate in other_list:
            probe = candidate.get("probe") or probe_media_file(str(candidate.get("path", "")))
            candidate["probe"] = probe
            if probe.get("dolby_vision") or (candidate.get("tag") or "").lower() == "dv":
                return candidate

    # Case B: base is DV, look for an HDR10 companion track to inject RPU into
    if base_probe.get("dolby_vision"):
        for candidate in other_list:
            probe = candidate.get("probe") or probe_media_file(str(candidate.get("path", "")))
            candidate["probe"] = probe
            tag = (candidate.get("tag") or candidate.get("type") or "").lower()
            if probe.get("hdr") and not probe.get("dolby_vision"):
                return candidate
            if "hdr" in tag:
                return candidate

    # Case C: probe-independent fallback — companion explicitly tagged "dv" and base is not DV.
    if not base_probe.get("dolby_vision"):
        for candidate in other_list:
            if (candidate.get("tag") or "").lower() == "dv":
                return candidate

    return None


def build_hybrid_output(
    video_track: dict[str, Any],
    other_videos: Iterable[dict[str, Any]],
    audio_tracks: list[dict[str, Any]],
    subtitle_tracks: list[dict[str, Any]],
    output_path: str,
    filename_base: str,
    chapters: list | None = None,
) -> str | None:
    """Build a hybrid DV + HDR10 output when the media probes match the script workflow; *chapters* are baked into the same mkvmerge command."""
    if not video_track:
        return None

    base_path_str = str(video_track.get("path") or "").strip()
    if not base_path_str:
        logger.warning("Hybrid mux skipped: base video path missing")
        return None

    base_path = Path(base_path_str)
    if not base_path.exists():
        logger.warning(f"Hybrid mux skipped: base video not found at {base_path}")
        return None

    selected_other = _select_hybrid_video(video_track, other_videos)
    if not selected_other:
        return None

    dv_path_str = str(selected_other.get("path") or "").strip()
    if not dv_path_str:
        logger.warning("Hybrid mux skipped: DV video path missing")
        return None

    dv_path = Path(dv_path_str)
    if not dv_path.exists():
        logger.warning(f"Hybrid mux skipped: DV video not found at {dv_path}")
        return None

    dovi_tool = get_dovi_tool_path()
    mkvmerge = get_mkvmerge_path()
    if not dovi_tool or not mkvmerge:
        logger.warning("Hybrid mux skipped: dovi_tool or mkvmerge not available")
        return None

    output_file = Path(output_path)
    if output_file.suffix.lower() != ".mkv":
        output_file = output_file.with_suffix(".mkv")
    output_file.parent.mkdir(parents=True, exist_ok=True)

    work_dir = output_file.parent / f"{filename_base}_hybrid_tmp"
    work_dir.mkdir(parents=True, exist_ok=True)

    base_hevc = work_dir / f"{filename_base}_hdr.hevc"
    dv_hevc = work_dir / f"{filename_base}_dv.hevc"
    rpu_file = work_dir / f"{filename_base}_rpu.bin"
    hybrid_hevc = work_dir / f"{filename_base}_hybrid.hevc"

    # Determine which of the two tracks is actually DV and which is HDR10,
    base_probe = video_track.get("probe") or probe_media_file(base_path_str)
    other_probe = selected_other.get("probe") or probe_media_file(dv_path_str)

    if base_probe.get("dolby_vision") and not other_probe.get("dolby_vision"):
        # base track is DV, other track is HDR10 → swap roles
        actual_dv_path = base_path
        actual_hdr_path = dv_path
        hdr_probe = other_probe
        logger.info("Hybrid: base=DV, other=HDR10 — extracting RPU from base, injecting into other")
    else:
        # base track is HDR10, other track is DV (normal case)
        actual_hdr_path = base_path
        actual_dv_path = dv_path
        hdr_probe = base_probe
        logger.info("Hybrid: base=HDR10, other=DV — extracting RPU from other, injecting into base")

    # Detect DV profile upfront so Profile 5/7 can be converted to 8.1 in a single extract-rpu pass.
    src_profile = _probe_dv_profile(actual_dv_path)
    convert_mode = {5: "3", 7: "2"}.get(src_profile) if src_profile is not None else None
    if src_profile is not None and convert_mode:
        dv_summary = f"DV Profile {src_profile} -> 8.1"
        dv_profile_label = "DV 8.1"
    elif src_profile is not None:
        dv_summary = f"DV Profile {src_profile}"
        dv_profile_label = f"DV {src_profile}"
    else:
        dv_summary = "DV"
        dv_profile_label = "DV"

    if context_tracker.should_print:
        hdr_res = hdr_probe.get("quality") or hdr_probe.get("resolution") or ""
        hdr_label = f"HDR10 ({hdr_res})" if hdr_res else "HDR10"
        console.print(f"\n[cyan][+][/cyan] [white]Hybrid:[/white] [green]{hdr_label} + {dv_summary}[/green]")

    if not _to_annexb_hdr10(actual_hdr_path, base_hevc):
        return None
    dv_is_mp4 = actual_dv_path.suffix.lower() in (".mp4", ".m4v")
    if dv_is_mp4:
        if not _dv_mp4_to_annexb(actual_dv_path, dv_hevc):
            return None
    else:
        if not _to_annexb(actual_dv_path, dv_hevc):
            return None

    extract_cmd = [dovi_tool]
    if convert_mode:
        logger.info(f"Hybrid: DV source is profile {src_profile}; extracting & converting RPU to 8.1 in one pass (dovi_tool -m {convert_mode})")
        extract_cmd.extend(["-m", convert_mode])
    extract_cmd.extend(["extract-rpu", str(dv_hevc), "-o", str(rpu_file)])

    if context_tracker.should_print:
        console.print(f"\n[cyan][+][/cyan] [white]Extracting RPU ({dv_profile_label})...[/white]")
    if not _run_command(extract_cmd, "dovi_tool extract-rpu"):
        return None

    # Fallback: if ffprobe did not report dv_profile, inspect the extracted RPU and convert if needed.
    if src_profile is None:
        src_profile = _rpu_profile(dovi_tool, rpu_file)
        convert_mode = {5: "3", 7: "2"}.get(src_profile) if src_profile is not None else None
        logger.debug(f"Src_profile resolved = {src_profile!r} -> convert_mode = {convert_mode!r}")
        if src_profile is None:
            logger.warning("profile rpu not detected, skipping conversion")
        elif convert_mode:
            logger.info(f"Hybrid: DV source is profile {src_profile}; converting RPU to 8.1 (dovi_tool -m {convert_mode})")
            dv_profile_label = "DV 8.1"
            if context_tracker.should_print:
                console.print(f"[cyan][+][/cyan] [white]Converting RPU (Profile {src_profile} -> 8.1)...[/white]")
            if not _run_command(
                [dovi_tool, "-m", convert_mode, "extract-rpu", str(dv_hevc), "-o", str(rpu_file)],
                "dovi_tool extract-rpu (convert to 8.1)",
            ):
                return None
        else:
            dv_profile_label = f"DV {src_profile}"

    dovi_label = f"[cyan]Inject[/cyan] [green]{filename_base}[/green] - [yellow]DoviTool[/yellow] \\[{dv_profile_label}]"
    if not _run_progress_command(
        [
            dovi_tool,
            "inject-rpu",
            "-i",
            str(base_hevc),
            "--rpu-in",
            str(rpu_file),
            "-o",
            str(hybrid_hevc),
        ],
        dovi_label,
        base_hevc,
        hybrid_hevc,
    ):
        return None

    if output_file.exists():
        try:
            output_file.unlink()
        except OSError as exc:
            logger.warning(f"Could not remove existing hybrid output {output_file}: {exc}")

    video_start_time_ms, video_frame_rate = _video_timing(actual_hdr_path)
    mux_cmd: list[str] = [
        mkvmerge,
        "-o",
        str(output_file),
        "--colour-matrix",
        "0:9",
        "--colour-primaries",
        "0:9",
        "--colour-transfer-characteristics",
        "0:16",
        "--colour-range",
        "0:1",
        "--language",
        "0:und",
        "--track-name",
        f"0:{video_track_name(str(base_path), hybrid=True, quality=base_probe.get('quality', ''))}",
        "--compression",
        "0:none",
    ]
    if video_frame_rate:
        mux_cmd.extend(["--default-duration", f"0:{video_frame_rate}"])
        logger.info(f"Hybrid: preserving source video frame rate ({video_frame_rate})")
    if video_start_time_ms:
        mux_cmd.extend(["--sync", f"0:{video_start_time_ms}"])
        logger.info(f"Hybrid: restoring source video start-time offset ({video_start_time_ms} ms)")
    mux_cmd.append(str(hybrid_hevc))

    valid_audios = [t for t in audio_tracks if Path(str(t.get("path") or "").strip()).exists()]
    if valid_audios and context_tracker.should_print:
        console.print(f"\n[cyan][+][/cyan] [white]Preparing {len(valid_audios)} audio track(s) for MKVMerge...[/white]")

    for idx, track in enumerate(audio_tracks):
        track_path_str = str(track.get("path") or "").strip()
        if not track_path_str:
            continue
        track_path = Path(track_path_str)
        if not track_path.exists():
            continue

        # Strip residual enca wrapper boxes left by live CENC segment decryption.
        lang_token = _mkvmerge_lang_flag(track).replace("-", "_")
        clean_audio = work_dir / f"{filename_base}_aud{idx}_{lang_token}.mp4"
        logger.info(f"Hybrid audio[{idx}] strip-enca: {track_path.name} → {clean_audio.name}")
        if _strip_enca(track_path, clean_audio) and clean_audio.exists() and clean_audio.stat().st_size > 0:
            logger.info(f"Hybrid audio[{idx}] strip-enca OK ({clean_audio.stat().st_size // 1024} KB)")
            track_path = clean_audio
        else:
            logger.warning(f"Hybrid audio[{idx}] strip-enca failed — using original: {track_path.name}")

        mux_cmd.extend(
            _mkvmerge_add_track("audio", str(track_path), _mkvmerge_lang_flag(track), track_title_and_iso_lang(track)[0], default=(idx == 0))
        )

    mux_cmd.extend(mkvmerge_subtitle_args([t for t in subtitle_tracks if Path(str(t.get("path") or "")).is_file()], default_audio_language(audio_tracks)))

    if chapters:
        chapters = prepare_chapters(chapters, get_video_duration(str(base_path)), str(output_file.parent))
    chapter_args, chapter_file = mkvmerge_chapters_args(chapters)
    mux_cmd.extend(chapter_args)

    mkv_label = f"[cyan]Mux[/cyan] [green]{output_file.name}[/green] - [yellow]MKVMerge[/yellow]"
    muxed = _run_progress_command(mux_cmd, mkv_label, hybrid_hevc, output_file, accept_warnings=True)
    if chapter_file:
        Path(chapter_file).unlink(missing_ok=True)
    if not muxed:
        return None

    if not output_file.exists() or output_file.stat().st_size <= 0:
        logger.error(f"Hybrid mux produced no output: {output_file}")
        return None

    logger.info(f"Hybrid output created: {output_file}")

    if CLEANUP_TMP:
        os_manager.fast_rmtree(work_dir)

    return str(output_file)