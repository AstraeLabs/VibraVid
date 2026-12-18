# 17.12.26

import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3

from VibraVid.core.muxing.helper.audio import (
    detect_image_mime,
    tag_track,
    write_lyrics_lrc,
)
from VibraVid.services._base import Entries
from VibraVid.services._base.site_search_manager import base_process_search_result
from VibraVid.services._base.tv_display_manager import map_playlist_path, map_podcast_path, map_song_path


def test_native_playlist_and_podcast_routing():
    called: list[str] = []

    def _series(sel, s, e, sc):
        called.append(sel.type)
        return True

    def _film(sel):
        called.append(sel.type)
        return "ok.mp3"

    for t in ("album", "playlist", "podcast"):
        ok = base_process_search_result(Entries(id="1", name="Test", type=t), download_series_func=_series)
        assert ok is True

    ok_ep = base_process_search_result(Entries(id="2", name="Ep 1", type="podcast_episode"), download_film_func=_film)
    assert ok_ep is True
    assert called == ["album", "playlist", "podcast", "podcast_episode"]


def test_path_mappers_multidisc_playlist_podcast():
    # Single-disc album keeps existing structure
    dirs1, fname1 = map_song_path(artist="Daft Punk", album="RAM", title="Intro", track_number=1, disc_number=1, total_discs=1)
    assert dirs1 == ["RAM"]
    assert fname1 == "01. Intro"

    # Multi-disc album automatically appends Disc N to prevent filename collisions
    dirs2, fname2 = map_song_path(artist="Daft Punk", album="RAM", title="Bonus", track_number=1, disc_number=2, total_discs=2)
    assert dirs2 == ["RAM", "Disc 2"]
    assert fname2 == "01. Bonus"

    # Playlist mapper
    pdirs, pfname = map_playlist_path(playlist="Road Trip", title="Track A", artist="Artist X", track_number=3)
    assert pdirs == ["Road Trip"]
    assert pfname == "03. Artist X - Track A"

    # Podcast mapper
    pod_dirs, pod_fname = map_podcast_path(show="Tech Talk", title="Episode One", pub_date="2026-12-17 10:00:00")
    assert pod_dirs == ["Tech Talk"]
    assert pod_fname == "2026-12-17 - Episode One"


def test_detect_image_mime():
    assert detect_image_mime(b"\xff\xd8\xff\xe0xxxx") == ("image/jpeg", ".jpg")
    assert detect_image_mime(b"\x89PNG\r\n\x1a\nxxxx") == ("image/png", ".png")
    assert detect_image_mime(b"RIFF\x00\x00\x00\x00WEBP") == ("image/webp", ".webp")


def test_extended_audio_tagging_and_sidecars(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")

    flac_file = tmp_path / "01. Test Track.flac"
    mp3_file = tmp_path / "01. Podcast Ep.mp3"
    subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2", str(flac_file)],
        check=True,
    )
    subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2", str(mp3_file)],
        check=True,
    )

    assert tag_track(
        str(flac_file),
        title="Test Track",
        artist="Artist A",
        album="Double Album",
        year="2026",
        release_date="2026-05-01",
        track_number=2,
        total_tracks=10,
        disc_number=2,
        total_discs=2,
        genre="Electronic",
        isrc="USQX91300105",
        label="Bullz Records",
        bpm=124.4,
        explicit=True,
        replaygain_track_gain=-7.5,
        lyrics="[00:01.00] Hello world",
    )
    f = FLAC(str(flac_file))
    assert f["tracknumber"] == ["2"]
    assert f["tracktotal"] == ["10"]
    assert f["discnumber"] == ["2"]
    assert f["disctotal"] == ["2"]
    assert f["isrc"] == ["USQX91300105"]
    assert f["organization"] == ["Bullz Records"]
    assert f["bpm"] == ["124"]
    assert f["itunesadvisory"] == ["1"]
    assert f["replaygain_track_gain"] == ["-7.50 dB"]
    assert f["date"] == ["2026-05-01"]

    assert tag_track(
        str(mp3_file),
        title="Podcast Ep",
        artist="Host",
        album="My Show",
        release_date="2026-12-17",
        track_number=1,
        total_tracks=50,
        disc_number=1,
        total_discs=1,
        comment="Show notes here",
        is_podcast=True,
    )
    id3 = ID3(str(mp3_file))
    assert str(id3["TRCK"]) == "1/50"
    assert str(id3["TPOS"]) == "1/1"
    assert str(id3["TCON"]) == "Podcast"
    assert str(id3["COMM::eng"]) == "Show notes here"

    lrc = write_lyrics_lrc(str(flac_file), "[00:01.00] Hello world")
    assert lrc and Path(lrc).is_file()
    assert "[00:01.00] Hello world" in Path(lrc).read_text(encoding="utf-8")


def test_mp4_downloader_raw_file_skips_video_pipeline(tmp_path, monkeypatch):
    from VibraVid.core.downloader import mp4 as mp4_mod
    from VibraVid.core.ui.tracker import context_tracker

    payload = b"raw-audio-bytes-1234567890" * 100

    class _FakeResp:
        status_code = 200
        headers = {"content-length": str(len(payload))}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=65536):
            yield payload

        def close(self):
            return None

    class _FakeClient:
        def get(self, url, headers=None, stream=False):
            return _FakeResp()

        def close(self):
            return None

    called = {"probe": False, "retag": False, "hooks": False, "sidecars": False}
    monkeypatch.setattr(mp4_mod, "create_client", lambda headers=None: _FakeClient())
    monkeypatch.setattr(mp4_mod.MP4FileDownloader, "_preflight_probe", lambda self, c, h: called.__setitem__("probe", True))
    monkeypatch.setattr(mp4_mod, "retag_file", lambda p: called.__setitem__("retag", True))
    monkeypatch.setattr(mp4_mod, "execute_hooks", lambda *a, **kw: called.__setitem__("hooks", True))
    monkeypatch.setattr(mp4_mod.Sidecars, "write_for", lambda *a, **kw: called.__setitem__("sidecars", True))

    prev_filter = context_tracker.audio_filter
    context_tracker.audio_filter = "it"
    try:
        out = tmp_path / "sample.flac"
        path, stopped, err = mp4_mod.MP4_Downloader(
            url="https://example.invalid/audio.flac",
            path=str(out),
            label="[bold cyan]Aud[/bold cyan] [yellow]\\[FLAC][/yellow]",
            check_content_type=False,
            sanitize_path=False,
            close_tracking=False,
            raw_file=True,
        )
    finally:
        context_tracker.audio_filter = prev_filter

    assert err is None
    assert stopped is False
    assert path == str(out)
    assert out.read_bytes() == payload
    assert called == {"probe": False, "retag": False, "hooks": False, "sidecars": False}
