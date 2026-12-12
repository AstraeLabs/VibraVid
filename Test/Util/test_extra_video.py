# 08.12.26

import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from VibraVid.core.downloader.base import BaseDownloader
from VibraVid.core.downloader.drm_keys import selected_video_height
from VibraVid.core.downloader.hls import HLS_Downloader
from VibraVid.core.downloader.util import extra_video
from VibraVid.core.downloader.util.extra_video import ExtraVideoOutputs, extra_output_path, remux_with_main
from VibraVid.core.drm.system import DRMType
from VibraVid.core.manifest.stream import Stream
from VibraVid.core.run_plan import RunPlan
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.ui.ui import build_table
from VibraVid.core.utils.quality import parse_quality_list
from VibraVid.core.velora.downloader import MediaDownloader
from VibraVid.setup import get_ffmpeg_path, get_ffprobe_path
from VibraVid.services._base import site_extra_args
from VibraVid.utils import config_manager
from VibraVid.services._base.site_extra_args import get_site_extra_args_schema, parse_site_extra_args


@pytest.fixture
def extra_request():
    """``--extra-video`` of the run and the login.toml ``args`` of the service (site options), restored afterwards."""
    previous = (context_tracker.extra_video, context_tracker.site_options)

    def _set(cli=None, login_args=None):
        context_tracker.extra_video = cli
        context_tracker.site_options = {"extra_video": login_args} if login_args is not None else None
    yield _set
    context_tracker.extra_video, context_tracker.site_options = previous


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("1080p", ["1080p"]),
        ("1080, 720p", ["1080p", "720p"]),
        ("4K;1080p+1080", ["2160p", "1080p"]),
        ("uhd 2k", ["2160p", "1440p"]),
    ],
)
def test_parse_quality_list(raw, expected):
    assert parse_quality_list(raw) == expected


@pytest.mark.parametrize("raw", ["best", "1080i", "0", "r=1080"])
def test_parse_quality_list_rejects_what_is_not_a_quality(raw):
    with pytest.raises(ValueError, match="not a video quality"):
        parse_quality_list(raw)


def test_run_plan_checks_extra_video():
    assert RunPlan.from_mapping({"extra_video": "1080p,720p"}).problems() == []
    problems = RunPlan.from_mapping({"extra_video": "best"}).problems()
    assert len(problems) == 1
    assert problems[0].startswith("--extra-video:")


def test_cli_flag_reaches_the_run_plan():
    from VibraVid.cli.run import setup_argument_parser

    parser, _ = setup_argument_parser({})
    args = parser.parse_args(["--extra-video", "1080p"])
    assert RunPlan.from_args(args).get("extra_video") == "1080p"


@pytest.mark.parametrize(
    ("main", "main_quality", "quality", "expected"),
    [
        ("/out/Dune [2160p].mkv", "2160p", "1080p", "/out/Dune [1080p].mkv"),
        ("/out/Dune 2160P.mkv", "2160p", "1080p", "/out/Dune 1080p.mkv"),
        ("/out/Dune.mkv", "2160p", "1080p", "/out/Dune [1080p].mkv"),
        ("/out/Dune.mkv", "", "720p", "/out/Dune [720p].mkv"),
        ("/out/12160p.mkv", "2160p", "1080p", "/out/12160p [1080p].mkv"),
    ],
)
def test_extra_output_path(main, main_quality, quality, expected):
    assert extra_output_path(os.path.normpath(main), main_quality, quality) == os.path.normpath(expected)


# ── velora: the extra qualities are downloaded with the other tracks ─────────

KID_MAIN = "54ca8855648e44cb8b02c484ddf7ebbd"
KID_480 = "74ef32ea0393483a993acb7b885ff34c"


class _FakeDRM:
    def __init__(self, kid):
        self.kid = kid

    def is_encrypted(self):
        return True

    def get_all_kids(self):
        return [self.kid]

    def get_all_drm_types(self):
        return [DRMType.PLAYREADY]

    def get_pssh_for(self, drm_type):
        return f"pssh-{self.kid}"

    def get_all_pssh_for(self, drm_type):
        return [f"pssh-{self.kid}"]

    def get_key_uri(self, drm_type, pssh):
        return None

    def get_kid_display(self):
        return self.kid


def _video(stream_id, width, height, bitrate, codecs="avc1.640028", **fields):
    return Stream(type="video", id=stream_id, width=width, height=height, resolution=f"{width}x{height}", bitrate=bitrate, codecs=codecs, **fields)


def _render(table) -> str:
    console = Console(width=220, record=True, file=io.StringIO())
    console.print(table)
    return console.export_text()


@pytest.fixture
def velora(tmp_path):
    md = MediaDownloader(url="https://cdn.example/master.m3u8", output_dir=str(tmp_path), filename="Fallout S01E01")
    md.streams = [
        _video("v720", 1280, 720, 2_100_000, selected=True),
        _video("v480", 854, 480, 1_200_000),
        Stream(type="audio", id="a_ita", language="ita", codecs="mp4a.40.2", selected=True),
    ]
    md.extra_video_qualities = ("720p", "480p", "1080p")
    return md


def test_an_extra_quality_is_picked_and_shown_selected(velora, caplog):
    main, v480 = velora.streams[0], velora.streams[1]
    velora._mark_extra_videos()

    assert [s.id for s in velora._extra_video_streams()] == ["v480"]
    assert v480.extra_quality == "480p" and not v480.selected  # the main video stays the only selected one
    assert main.selected and not getattr(main, "extra_quality", "")
    assert "1080p skipped, this title has no 1080p video" in caplog.text

    row = next(line for line in _render(build_table(velora.streams)).splitlines() if "854x480" in line)
    assert " X " in row and "480p copy" in row


def test_the_extra_video_follows_the_video_preferences(velora):
    velora.streams.append(_video("v480h", 854, 480, 900_000, codecs="hvc1.1.6.L93.B0"))
    velora.custom_filters = {"prefer_h265": True}
    velora._mark_extra_videos()
    assert [s.id for s in velora._extra_video_streams()] == ["v480h"]
    assert not any(s.selected for s in velora.streams if s.id.startswith("v480"))


def test_the_extra_video_is_downloaded_with_the_other_tracks(velora, monkeypatch):
    seen = []
    monkeypatch.setattr(velora, "_download_stream", lambda stream, bar_manager: seen.append(stream.id))
    velora._mark_extra_videos()
    velora.start_download(show_progress=False)

    main_key = velora._stream_task_key(velora.streams[0])
    extra_key = velora._stream_task_key(velora.streams[1])
    bars = dict(velora._get_prebuilt_tasks())
    assert sorted(seen) == ["a_ita", "v480", "v720"]
    assert extra_key != main_key and "480p" in bars[extra_key] and "720p" in bars[main_key]
    assert velora._out_filename(velora.streams[1], "ts") == "Fallout S01E01.extra-480p.ts"
    assert velora._out_filename(velora.streams[0], "ts") == "Fallout S01E01.ts"


def test_the_status_keeps_the_extra_video_apart(velora, tmp_path):
    for name in ("Fallout S01E01.ts", "Fallout S01E01.extra-480p.ts", "Fallout S01E01.ita.m4a"):
        (tmp_path / name).write_bytes(b"x")
    status = velora._build_status([], [])

    assert Path(status["video"]["path"]).name == "Fallout S01E01.ts"
    assert [(e["quality"], Path(e["path"]).name) for e in status["extra_videos"]] == [("480p", "Fallout S01E01.extra-480p.ts")]
    assert [Path(a["path"]).name for a in status["audios"]] == ["Fallout S01E01.ita.m4a"]


def test_an_extra_video_without_its_key_is_left_out(velora, printed):
    velora.streams[0].drm = _FakeDRM(KID_MAIN)
    velora.streams[1].drm = _FakeDRM(KID_480)
    velora.key = [f"{KID_MAIN}:{'1' * 32}"]
    velora._mark_extra_videos()
    velora._drop_keyless_extra_videos()

    assert velora._extra_video_streams() == []
    assert "480p copy is skipped: no decryption key" in printed()


def test_the_keys_and_the_cdm_level_include_the_extra_video(velora):
    velora.streams[0].drm = _FakeDRM(KID_MAIN)
    velora.streams[1].drm = _FakeDRM(KID_480)
    velora.extra_video_qualities = ("1080p",)
    velora.streams.append(_video("v1080", 1920, 1080, 5_000_000, drm=_FakeDRM("0" * 32)))
    velora._mark_extra_videos()
    stub = SimpleNamespace(has_drm=True, m3u8_url="https://cdn.example/master.m3u8", headers={})

    kids = {entry["kid"] for entry in HLS_Downloader._collect_drm_from_streams(stub, velora.streams)[DRMType.PLAYREADY]}
    assert kids == {KID_MAIN, "0" * 32}  # the 480p is not downloaded, so not licensed
    assert selected_video_height(velora.streams) == 1080


def test_no_extra_video_for_a_live_stream(velora, caplog):
    velora.streams[0].is_live = True
    with caplog.at_level("INFO"):
        velora._mark_extra_videos()
    assert velora._extra_video_streams() == []
    assert "skipped for live streams" in caplog.text


@pytest.mark.parametrize(
    ("cli", "login_args", "expected"),
    [
        ("1080p, 480", None, ("1080p", "480p")),  # --extra-video
        (None, "720p", ("720p",)),  # args = "--extra-video 720p" in login.toml
        ("1080p", "720p", ("1080p",)),  # the command line wins
        (None, None, ()),  # off
        ("best", None, ()),  # not a quality: ignored
    ],
)
def test_the_media_downloader_gets_the_requested_qualities(tmp_path, extra_request, cli, login_args, expected):
    extra_request(cli, login_args)
    job = SimpleNamespace(
        output_dir=str(tmp_path), filename_base="Dune", manifest_refresh_fn=None, cookies=None, download_id=None,
        site_name="test", max_segments=None, max_time=None,
    )
    md = BaseDownloader._new_media_downloader(job, "https://cdn.example/master.m3u8", {}, None, "hls")
    assert md.extra_video_qualities == expected


def test_no_extra_video_key_in_config_toml():
    assert config_manager.config.get("DOWNLOAD", "extra_video", default=None) is None


def _fake_service(monkeypatch, register=None):
    module = SimpleNamespace(register_cli_args=register) if register else SimpleNamespace()
    lazy = SimpleNamespace(get_module=lambda: module)
    monkeypatch.setattr(site_extra_args, "load_search_functions", lambda: {"demo_search": lazy})


def _demo_register(parser):
    parser.add_argument("--country", dest="country", default=None)
    return ["country"]


@pytest.mark.parametrize("register", [_demo_register, None])
def test_login_args_take_extra_video_for_every_service(monkeypatch, register):
    _fake_service(monkeypatch, register)
    parsed = parse_site_extra_args("demo", "--extra-video 1080p --country es" if register else "--extra-video 1080p")
    flags = [arg["flag"] for arg in get_site_extra_args_schema("demo")]

    assert parsed["extra_video"] == "1080p"
    assert flags == (["--country", "--extra-video"] if register else ["--extra-video"])  # the GUI "Custom CLI options" lists it too
    assert get_site_extra_args_schema("missing") == []


# ── after the merge: each extra video muxed with the main file's tracks ──────


class _Download(ExtraVideoOutputs):
    def __init__(self, tmp_path):
        self.output_dir = str(tmp_path / "tmp")
        self.output_path = str(tmp_path / "out" / "Dune.mkv")
        self.filename_base = "Dune"
        self.download_id = None
        self.media_downloader = SimpleNamespace(extra_video_qualities=("1080p", "720p"))
        os.makedirs(self.output_dir)
        os.makedirs(os.path.dirname(self.output_path))


@pytest.fixture
def download(tmp_path, monkeypatch):
    main_file = tmp_path / "tmp" / "Dune.mkv"
    remuxed = []

    def fake_remux(video_path, main_path, out_path, title):
        remuxed.append((video_path, main_path, title))
        shutil.copy(video_path, out_path)
        return True

    monkeypatch.setattr(extra_video, "remux_with_main", fake_remux)
    monkeypatch.setattr(extra_video, "get_media_metadata", lambda path, with_bitrate=True: {"quality": "2160p"})
    monkeypatch.setattr(extra_video, "is_mpegts_file", lambda path: False)
    monkeypatch.setattr(extra_video, "video_track_name", lambda path, quality="": quality)
    monkeypatch.setattr(extra_video, "retag_file", lambda path: True)
    job = _Download(tmp_path)
    main_file.write_bytes(b"main")
    job.main_file = str(main_file)
    job.remuxed = remuxed
    return job


def _downloaded(job, *qualities) -> dict:
    extras = []
    for quality in qualities:
        path = os.path.join(job.output_dir, f"Dune.extra-{quality}.mp4")
        with open(path, "wb") as handle:
            handle.write(quality.encode())
        extras.append({"quality": quality, "path": path})
    return {"extra_videos": extras}


def test_saves_each_extra_quality_next_to_the_main_file(download, printed):
    download._save_extra_videos(download.main_file, _downloaded(download, "1080p", "720p"))

    assert [title for _, _, title in download.remuxed] == ["1080p", "720p"]
    assert all(main == download.main_file for _, main, _ in download.remuxed)

    download._place_extra_videos()
    out_dir = os.path.dirname(download.output_path)
    assert sorted(os.listdir(out_dir)) == ["Dune [1080p].mkv", "Dune [720p].mkv"]
    assert "copy" not in printed()  # saved quietly, only the log says so


def test_a_video_that_did_not_arrive_is_reported(download, printed):
    status = {"extra_videos": [{"quality": "480p", "path": os.path.join(download.output_dir, "missing.mp4")}]}
    download._save_extra_videos(download.main_file, status)
    assert download._extra_videos == () and download.remuxed == []
    assert "480p copy was not saved" in printed()


def test_nothing_to_mux_without_extra_videos(download):
    download._save_extra_videos(download.main_file, {"video": {"path": download.main_file}})
    assert download._extra_videos == () and download.remuxed == []


def test_off_without_a_manifest(download, extra_request, caplog):
    extra_request("1080p")
    download.media_downloader = SimpleNamespace(extra_video_qualities=())
    with caplog.at_level("INFO"):
        download._save_extra_videos(download.main_file, {})
    assert "not available for this download" in caplog.text


# ── the real mux ──────────────────────────────────────────────────────────────


def _probe(path: str) -> dict:
    out = subprocess.run(
        [get_ffprobe_path(), "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-of", "json", path],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)


@pytest.mark.skipif(not (get_ffmpeg_path() and get_ffprobe_path()), reason="ffmpeg not installed")
@pytest.mark.parametrize("ext", ["mkv", "mp4"])
def test_remux_keeps_every_track_of_the_main_file(tmp_path, ext):
    ffmpeg = get_ffmpeg_path()
    srt = tmp_path / "it.srt"
    chapters = tmp_path / "chapters.txt"
    main = tmp_path / f"main.{ext}"
    video = tmp_path / "video.mp4"
    out = tmp_path / f"out.{ext}"
    srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nCiao\n", encoding="utf-8")
    chapters.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=Uno\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=2000\ntitle=Due\n", encoding="utf-8")
    subtitle_codec = "srt" if ext == "mkv" else "mov_text"
    subprocess.run([
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2", "-f", "lavfi", "-i", "sine=duration=2",
        "-i", str(srt), "-i", str(chapters),
        "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map_chapters", "3",
        "-c:v", "mpeg4", "-c:a", "aac", "-c:s", subtitle_codec,
        "-metadata", "title=Dune", "-metadata:s:a:0", "language=ita", "-metadata:s:s:0", "language=ita",
        str(main),
    ], check=True)
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=2", "-c:v", "mpeg4", str(video)], check=True)

    assert remux_with_main(str(video), str(main), str(out), "120p")

    probe = _probe(str(out))
    kinds = [s["codec_type"] for s in probe["streams"] if s["codec_type"] != "data"]
    video_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert kinds == ["video", "audio", "subtitle"]
    assert video_stream["width"] == 160
    tags = video_stream["tags"]
    assert "120p" in (tags.get("title"), tags.get("name"), tags.get("handler_name"))  # an MP4 track keeps it as its name (ffmpeg 8+) or handler
    assert all(s["tags"].get("language") == "ita" for s in probe["streams"] if s["codec_type"] in ("audio", "subtitle"))
    assert [c["tags"]["title"] for c in probe["chapters"]] == ["Uno", "Due"]
    assert probe["format"]["tags"].get("title") == "Dune"


# ── a copy that fails only loses the copy ────────────────────────────────────


def _main_error(md) -> str | None:
    job = object.__new__(BaseDownloader)
    job.media_downloader = md
    return job._decrypt_failure_message()


def test_a_copy_that_stays_encrypted_does_not_fail_the_main_file(velora):
    velora._mark_extra_videos()
    main, copy = velora.streams[0], velora.streams[1]
    bars = SimpleNamespace(handle_progress_line=lambda line: None)

    velora._skip_stream_wrong_key(copy, KID_480, bars)
    assert velora.decrypt_failures == [] and _main_error(velora) is None
    assert velora.extra_video_failures == {"480p": f"still encrypted, wrong key for KID: {KID_480}"}

    velora._skip_stream_wrong_key(main, KID_MAIN, bars)  # the main video still does
    assert "still encrypted" in _main_error(velora)


def test_the_missing_segments_of_a_copy_are_not_counted_for_the_main_file(velora, monkeypatch):
    def download(stream, _bar_manager):
        if getattr(stream, "extra_quality", ""):
            velora._failed_segments.append(("480p", [(1, "url"), (2, "url")]))
            velora.extra_video_missing[stream.extra_quality] = 2
        elif stream.type == "audio":
            velora._failed_segments.append(("ita", [(7, "url")]))

    monkeypatch.setattr(velora, "_download_stream", download)
    velora._mark_extra_videos()
    velora.start_download(show_progress=False)

    assert velora.had_failed_segments == 1  # only the audio one
    assert velora.extra_video_missing == {"480p": 2}


@pytest.mark.parametrize(("is_gui", "saved"), [(True, ["720p"]), (False, ["1080p", "720p"])])
def test_a_copy_with_missing_segments_is_kept_like_the_main_file(download, printed, monkeypatch, is_gui, saved):
    """The GUI refuses a file with holes, the CLI keeps it: the same rule for the copies."""
    monkeypatch.setattr(context_tracker, "is_gui", is_gui)
    download.media_downloader.extra_video_missing = {"1080p": 3}
    download._save_extra_videos(download.main_file, _downloaded(download, "1080p", "720p"))

    assert [extra.quality for extra in download._extra_videos] == saved
    assert ("The 1080p copy was not saved: 3 segment(s) failed to download" in printed()) is is_gui


def test_an_encrypted_copy_is_never_saved_and_the_reason_is_printed(download, printed):
    download.media_downloader.extra_video_failures = {"1080p": "still encrypted, wrong key for KID: aa"}
    download._save_extra_videos(download.main_file, _downloaded(download, "1080p", "720p"))

    assert [extra.quality for extra in download._extra_videos] == ["720p"]
    assert "The 1080p copy was not saved: still encrypted, wrong key for KID: aa" in printed()
