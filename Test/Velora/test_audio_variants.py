# 09.12.26

"""More audio tracks of one language (two codecs: -sa "ita,EAC3;ita,AAC", or "all"): each gets its own bar, temp folder and file, and the muxed file names them by codec."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from VibraVid.core.manifest.stream import Stream
from VibraVid.core.muxing import merge
from VibraVid.core.utils.language import track_title_and_iso_lang
from VibraVid.core.utils.track_order import order_tracks
from VibraVid.core.velora.downloader import MediaDownloader
from VibraVid.setup import get_ffmpeg_path, get_ffprobe_path

TITLE = "Fallout S01E01"


def _tool(getter):
    try:
        path = getter()
    except Exception:
        return None
    return path if path and os.path.exists(path) else None


FFMPEG = _tool(get_ffmpeg_path)
FFPROBE = _tool(get_ffprobe_path)


def _audio(stream_id, language, codecs, bitrate, **fields):
    return Stream(type="audio", id=stream_id, language=language, resolved_language=language, codecs=codecs, bitrate=bitrate, **fields)


@pytest.fixture
def velora(tmp_path):
    md = MediaDownloader(url="https://cdn.example/master.mpd", output_dir=str(tmp_path), filename=TITLE)
    md.streams = [
        Stream(type="video", id="v1080", width=1920, height=1080, resolution="1920x1080", bitrate=5_000_000, codecs="avc1.640028"),
        _audio("ita_aac", "ita", "mp4a.40.2", 128_000, channels="2"),
        _audio("ita_aac96", "ita", "mp4a.40.2", 96_000, channels="2"),
        _audio("ita_eac3", "ita", "ec-3", 640_000, channels="6"),
        _audio("ita_ad", "ita", "mp4a.40.2", 128_000, is_ad=True),
        _audio("eng_eac3", "eng", "ec-3", 640_000, channels="6"),
    ]
    return md


def _select(md, audio_filter):
    md.custom_filters = {"audio": audio_filter, "video": "best", "subtitle": "false"}
    md._apply_selection()
    md._mark_audio_variants()
    return {s.id: s for s in md.streams if s.type == "audio" and s.selected}


def test_two_codecs_of_one_language_get_their_own_bar_folder_and_file(velora):
    picked = _select(velora, "ita,EAC3;ita,AAC")
    main, second = picked["ita_eac3"], picked["ita_aac"]

    assert set(picked) == {"ita_eac3", "ita_aac"}
    assert (velora._stream_task_key(main), velora._stream_task_key(second)) == ("aud_ita", "aud_ita_aac")
    assert (velora._out_filename(main, "m4s"), velora._out_filename(second, "m4s")) == (f"{TITLE}.ita.m4a", f"{TITLE}.ita.aac.m4a")
    assert velora._make_stream_dir(main, "dash") != velora._make_stream_dir(second, "dash")
    assert (track_title_and_iso_lang(main), track_title_and_iso_lang(second)) == (("Italian [E-AC-3]", "ita"), ("Italian [AAC]", "ita"))


def test_the_first_group_of_the_filter_is_the_main_track(velora):
    picked = _select(velora, "ita,AAC;ita,EAC3")

    assert velora._out_filename(picked["ita_aac"], "m4s") == f"{TITLE}.ita.m4a"
    assert velora._out_filename(picked["ita_eac3"], "m4s") == f"{TITLE}.ita.eac3.m4a"
    assert (picked["ita_aac"].audio_rank, picked["ita_eac3"].audio_rank) == (0, 1)


def test_one_track_per_language_keeps_the_plain_names(velora):
    picked = _select(velora, "ita|eng")

    assert [velora._stream_task_key(s) for s in picked.values()] == ["aud_ita", "aud_eng"]
    assert [velora._out_filename(s, "m4s") for s in picked.values()] == [f"{TITLE}.ita.m4a", f"{TITLE}.eng.m4a"]
    assert [track_title_and_iso_lang(s)[0] for s in picked.values()] == ["Italian", "English"]


def test_all_takes_every_track_without_a_clash(velora):
    picked = _select(velora, "all")
    names = [velora._out_filename(s, "m4s") for s in picked.values()]
    keys = [velora._stream_task_key(s) for s in picked.values()]

    assert len(set(names)) == len(names) == 5 and len(set(keys)) == len(keys) == 5
    assert velora._out_filename(picked["ita_aac96"], "m4s") == f"{TITLE}.ita.aac-96k.m4a"  # same codec as the main one: its bitrate tells them apart
    assert track_title_and_iso_lang(picked["ita_aac"])[0] == "Italian [AAC 128 kb/s]"
    assert track_title_and_iso_lang(picked["ita_aac96"])[0] == "Italian [AAC 96 kb/s]"


def test_an_audio_description_has_its_own_bar_without_a_codec_title(velora):
    picked = _select(velora, "all")
    ad = picked["ita_ad"]

    assert velora._stream_task_key(ad) == "aud_ita_ad"
    assert velora._out_filename(ad, "m4s") == f"{TITLE}.ita_ad.m4a"
    assert track_title_and_iso_lang(ad)[0] == "Italian [AD]"


def test_every_track_has_its_progress_bar(velora, monkeypatch):
    seen = []
    monkeypatch.setattr(velora, "_download_stream", lambda stream, *_args, **_kwargs: seen.append(stream.id))
    _select(velora, "ita,EAC3;ita,AAC")
    velora.start_download(show_progress=False)
    bars = dict(velora._get_prebuilt_tasks())

    assert sorted(seen) == ["ita_aac", "ita_eac3", "v1080"]
    assert "E-AC-3" in bars["aud_ita"] and "AAC" in bars["aud_ita_aac"]


@pytest.fixture
def two_italian_files(velora, tmp_path):
    _select(velora, "ita,EAC3;ita,AAC")
    for name in (f"{TITLE}.mp4", f"{TITLE}.ita.aac.m4a", f"{TITLE}.ita.m4a", f"{TITLE}.eng.m4a"):
        (tmp_path / name).write_bytes(b"x")
    return velora._build_status([], [])


def test_the_status_names_the_language_and_the_codec(two_italian_files):
    audios = {Path(a["path"]).name: a for a in two_italian_files["audios"]}

    assert audios[f"{TITLE}.ita.aac.m4a"]["name"] == "ita" and audios[f"{TITLE}.ita.aac.m4a"]["language_iso3"] == "ita"
    assert track_title_and_iso_lang(audios[f"{TITLE}.ita.m4a"]) == ("Italian [E-AC-3]", "ita")
    assert track_title_and_iso_lang(audios[f"{TITLE}.ita.aac.m4a"]) == ("Italian [AAC]", "ita")
    assert track_title_and_iso_lang(audios[f"{TITLE}.eng.m4a"]) == ("English", "eng")


@pytest.mark.parametrize("audio_filter", ["", "ita,EAC3;ita,AAC", "eng|ita"])
def test_the_main_track_is_muxed_right_before_its_second(two_italian_files, audio_filter):
    """The files come in alphabetical order ("ita.aac" before "ita"); a filter without languages keeps the order of the languages."""
    ordered = [Path(a["path"]).name for a in order_tracks(two_italian_files["audios"], "audio", audio_filter)]
    italian = [f"{TITLE}.ita.m4a", f"{TITLE}.ita.aac.m4a"]

    assert ordered == ([*italian, f"{TITLE}.eng.m4a"] if audio_filter.startswith("ita") else [f"{TITLE}.eng.m4a", *italian])


def test_streams_and_files_mux_in_the_same_order(velora, two_italian_files):
    """The streaming mux orders the streams, join_media the files: same function, same result."""
    streams = [s for s in velora.streams if s.type == "audio" and s.selected]
    by_stream = [track_title_and_iso_lang(s)[0] for s in order_tracks(list(reversed(streams)), "audio", "ita,EAC3;ita,AAC")]
    by_file = [track_title_and_iso_lang(a)[0] for a in order_tracks(two_italian_files["audios"], "audio", "ita,EAC3;ita,AAC")]

    assert by_stream == ["Italian [E-AC-3]", "Italian [AAC]"]
    assert by_file == [*by_stream, "English"]


@pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not available")
def test_join_media_writes_both_italian_tracks(two_italian_files, tmp_path, monkeypatch):
    sources = {
        f"{TITLE}.mp4": ["-f", "lavfi", "-i", "color=c=black:s=160x120:d=2", "-c:v", "libx264"],
        f"{TITLE}.ita.m4a": ["-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "eac3", "-f", "mp4"],
        f"{TITLE}.ita.aac.m4a": ["-f", "lavfi", "-i", "sine=frequency=660:duration=2", "-c:a", "aac"],
        f"{TITLE}.eng.m4a": ["-f", "lavfi", "-i", "sine=frequency=880:duration=2", "-c:a", "aac"],
    }
    for name, args in sources.items():
        subprocess.run([FFMPEG, "-v", "error", "-y", *args, str(tmp_path / name)], check=True)
    monkeypatch.setattr(merge, "MUX_ENGINE", "ffmpeg")

    audios = order_tracks(two_italian_files["audios"], "audio", "ita,EAC3;ita,AAC")
    out, result = merge.join_media(two_italian_files["video"]["path"], audios, [], str(tmp_path / "out.mkv"))
    probed = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-select_streams", "a", "-print_format", "json", str(out)], capture_output=True, text=True, check=True)
    tracks = [(s["codec_name"], s["tags"].get("language"), s["tags"].get("title"), s["disposition"]["default"]) for s in json.loads(probed.stdout)["streams"]]

    assert not result.get("exit_code")
    assert tracks == [("eac3", "ita", "Italian [E-AC-3]", 1), ("aac", "ita", "Italian [AAC]", 0), ("aac", "eng", "English", 0)]
