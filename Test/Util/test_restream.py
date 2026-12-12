# 11.12.26
"""VibraVid.restream without the web GUI: what may be streamed, the playlists, the ``.strm`` files (a fake site on 127.0.0.1, no service)."""

import sys
from pathlib import Path
from types import SimpleNamespace

workspace_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(workspace_root))

import pytest

from Test.restream_media import KID, SECONDS, Site, build_site
from VibraVid.core.manifest.stream import Segment, Stream
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.velora.downloader import MediaDownloader
from VibraVid.core.velora.util._hls import parse_hls_variant_playlist
from VibraVid.remote.capture import reject_if_capturing
from VibraVid.restream import RestreamError, StreamItem, library, playlist, protection
from VibraVid.restream.tracks import Piece, Source, Track, collect_tracks
from VibraVid.services._base.tv_download_manager import process_episode_download
from VibraVid.utils import config_manager

PROTECTED_MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="static" mediaPresentationDuration="PT12S">
 <Period><AdaptationSet mimeType="video/mp4" contentType="video">
  <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc" cenc:default_KID="01234567-89ab-cdef-0123-456789abcdef"/>
  <Representation id="v" bandwidth="900000" width="320" height="180"><BaseURL>video.mp4</BaseURL></Representation>
 </AdaptationSet></Period>
</MPD>
"""


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    return build_site(tmp_path_factory.mktemp("site"))


@pytest.fixture
def site(media):
    running = Site(media)
    yield running
    running.close()


@pytest.fixture
def gui_context():
    context_tracker.is_gui = True
    yield
    context_tracker.is_gui = False
    type(context_tracker)._global_is_gui = False


def parsed(tmp_path, url: str, content: str | None = None, protocol: str | None = None) -> MediaDownloader:
    downloader = MediaDownloader(url, str(tmp_path / "work"), "title", manifest_content=content, manifest_protocol=protocol)
    downloader.custom_filters = {"video": "best", "audio": "all", "subtitle": "false"}
    downloader.parse_stream(show_table=False)
    return downloader


# --- what may be streamed -------------------------------------------------------------------------------------------------------
def test_protected_manifest(site, tmp_path, gui_context):
    downloader = parsed(tmp_path, f"{site.url}/dashfile/index.mpd", PROTECTED_MPD, "dash")

    with pytest.raises(protection.ProtectedError, match="protected by"):
        collect_tracks(downloader)
    assert site.requests == []  # not even the first bytes of the video


def test_key_given_by_the_service(site, tmp_path, gui_context):
    with pytest.raises(protection.ProtectedError):
        collect_tracks(parsed(tmp_path, f"{site.url}/ts/master.m3u8"), key=f"{KID}:{KID}")


@pytest.mark.parametrize("enc, allowed", [
    ({"method": "NONE"}, True),
    ({"method": "AES-128", "key_url": "https://cdn/key"}, True),
    ({"method": "AES-128", "key_url": "skd://key"}, False),
    ({"method": "SAMPLE-AES", "key_url": "https://cdn/key"}, False),
    ({"method": "SAMPLE-AES-CTR", "key_url": "data:text/plain;base64,AA"}, False),
])
def test_segment_encryption(enc, allowed):
    stream = Stream(type="video", format="hls")
    if allowed:
        protection.check_segments(stream, [{"enc": enc}])
    else:
        with pytest.raises(protection.ProtectedError):
            protection.check_segments(stream, [{"enc": {"method": "NONE"}}, {"enc": enc}])


@pytest.mark.parametrize("probe_works", [True, False])
def test_encrypted_file_the_manifest_says_nothing_about(media, monkeypatch, probe_works):
    if not probe_works:
        monkeypatch.setattr(protection.DRMProbe, "inspect", lambda self, data: (False, None, False, None, None))

    protection.check_bytes((media / "mp4" / "film.mp4").read_bytes())
    protection.check_bytes((media / "fmp4" / "video" / "init.mp4").read_bytes())
    with pytest.raises(protection.ProtectedError):
        protection.check_bytes((media / "drm" / "film.mp4").read_bytes())


def test_live_channels(site, tmp_path, gui_context):
    downloader = parsed(tmp_path, f"{site.url}/ts/master.m3u8")
    for stream in downloader.streams:
        stream.is_live = True
    with pytest.raises(RestreamError, match="Live"):
        collect_tracks(downloader)


def test_dash_without_its_audio_is_not_added_silent(site, tmp_path, gui_context):
    downloader = parsed(tmp_path, f"{site.url}/dash/index.mpd")
    for stream in downloader.streams:
        stream.selected = stream.type == "video"
    with pytest.raises(RestreamError, match="audio"):
        collect_tracks(downloader)


def test_periods_with_their_own_init(site, tmp_path, gui_context):
    downloader = parsed(tmp_path, f"{site.url}/dash/index.mpd")
    video = next(s for s in downloader.streams if s.type == "video" and s.selected)
    video.segments = [Segment(f"{site.url}/{p}/{kind}", 0, kind, period_idx=p) for p in (1, 2) for kind in ("init", "media")]
    with pytest.raises(RestreamError, match="several parts"):
        collect_tracks(downloader)


def test_download_tools_without_a_playable_source():
    context_tracker.strm = {"site": "x", "payload": {}}
    try:
        with pytest.raises(RestreamError, match="yt-dlp"):
            reject_if_capturing("yt-dlp")
    finally:
        context_tracker.strm = None


# --- tracks ---------------------------------------------------------------------------------------------------------------------
def test_single_file_tracks_are_cut_on_their_fragments(site, tmp_path, gui_context):
    source = collect_tracks(parsed(tmp_path, f"{site.url}/dashfile/index.mpd"))
    video = source.track("video")
    size = (site.root / "dashfile" / "video.mp4").read_bytes().index(b"mfra") - 4  # the index at the end of the file is not media

    assert sum(piece.seconds for piece in video.pieces) == pytest.approx(SECONDS, abs=0.1)
    assert len(video.pieces) >= 5 and video.extension == "m4s"
    assert video.pieces[-1].headers["Range"].endswith(f"-{size - 1}")
    assert [track.language for track in source.tracks.values() if track.kind == "audio"] == ["it-IT"]


def test_unknown_lengths_share_the_length_of_the_track(site, tmp_path, gui_context):
    downloader = parsed(tmp_path, f"{site.url}/ts/index.m3u8")
    downloader._plan_hls_segments = lambda stream, content: [
        {"url": f"{site.url}/ts/{n}.ts", "seg_type": "media", "enc": {"method": "NONE"}, "duration": 4.0 if n == 0 else 0.0} for n in range(3)]
    downloader.streams[0].duration = 12.0

    assert [piece.seconds for piece in collect_tracks(downloader).track("video").pieces] == [4.0, 4.0, 4.0]


# --- playlists ------------------------------------------------------------------------------------------------------------------
def test_media_playlist():
    iv = "0" * 31
    track = Track("video", "video", [
        Piece("a", seconds=2.0, key=("k1", iv + "1")), Piece("b", seconds=2.5, key=("k1", iv + "2")),
        Piece("c", seconds=1.0, key=("k2", iv + "3"), discontinuity=True), Piece("d", seconds=1.0),
    ])

    assert playlist.media_playlist(track).splitlines() == [
        "#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:3", "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD",
        f'#EXT-X-KEY:METHOD=AES-128,URI="video/key0.bin",IV=0x{iv}1', "#EXTINF:2.000000,", "video/0.ts",
        f'#EXT-X-KEY:METHOD=AES-128,URI="video/key0.bin",IV=0x{iv}2', "#EXTINF:2.500000,", "video/1.ts",
        "#EXT-X-DISCONTINUITY", f'#EXT-X-KEY:METHOD=AES-128,URI="video/key1.bin",IV=0x{iv}3', "#EXTINF:1.000000,", "video/2.ts",
        "#EXT-X-KEY:METHOD=NONE", "#EXTINF:1.000000,", "video/3.ts",
        "#EXT-X-ENDLIST",
    ]


def test_master_playlist_gives_every_audio_its_own_name():
    pieces = [Piece("a", seconds=1.0)]
    audios = [Track(f"audio{n}", "audio", pieces, language="it", name='Ita "AD"', channels=channels) for n, channels in ((1, "2"), (2, "5.1"))]
    source = Source({}, {track.id: track for track in [Track("video", "video", pieces, width=1920, height=1080, bandwidth=10), *audios]})
    lines = playlist.master_playlist(source).splitlines()

    assert [line.split("NAME=")[1].split(",")[0] for line in lines if "TYPE=AUDIO" in line] == ['"Ita \'AD\'"', '"Ita \'AD\' 2"']
    assert [("DEFAULT=YES" in line, "CHANNELS" in line) for line in lines if "TYPE=AUDIO" in line] == [(True, True), (False, False)]
    assert lines[-2:] == ['#EXT-X-STREAM-INF:BANDWIDTH=10,RESOLUTION=1920x1080,AUDIO="audio"', "video.m3u8"]


# --- the parser, shared with the downloads ------------------------------------------------------------------------------------------
def test_parser_keeps_what_the_player_needs():
    segments, init = parse_hls_variant_playlist("\n".join([
        "#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:7", '#EXT-X-MAP:URI="all.mp4",BYTERANGE="720@100"',
        "#EXTINF:2,", "#EXT-X-BYTERANGE:50@820", "all.mp4", "#EXT-X-DISCONTINUITY", "#EXTINF:2,", "#EXT-X-BYTERANGE:60", "all.mp4",
        "#EXTINF:2,", "#EXT-X-DISCONTINUITY", "b.mp4",
    ]), "https://cdn/")

    assert init == "https://cdn/all.mp4" and segments[0]["init_headers"] == {"Range": "bytes=100-819"}
    assert [s["sequence"] for s in segments] == [7, 8, 9]
    assert [s.get("discontinuity", False) for s in segments] == [False, True, True]
    assert segments[1]["headers"] == {"Range": "bytes=870-929"}


# --- episodes -------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("exact, asked, expected", [(True, "2", [2]), (True, "1", [2]), (False, "2", [3])])
def test_episode_numbers_before_positions(exact, asked, expected):
    """Episodes 2, 3, 4: "2" is the number of the first one; a number that does not exist is still taken as a position."""
    got = []
    context_tracker.exact_episode = exact
    try:
        scraper = SimpleNamespace(getEpisodeSeasons=lambda season: [{"number": n} for n in (2, 3, 4)])
        process_episode_download(1, scraper, lambda ep, season, number: got.append(number) or ("x", False), False, asked)
    finally:
        context_tracker.exact_episode = False

    assert got == expected


# --- files ----------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def restream_config(monkeypatch, tmp_path):
    values = {("RESTREAM", "enabled"): True, ("RESTREAM", "base_url"): "http://192.168.1.10:8000/", ("RESTREAM", "output"): "", ("OUTPUT", "root_path"): str(tmp_path / "Video")}
    original = config_manager.config.get
    monkeypatch.setattr(config_manager.config, "get", lambda section, key, *args, **kwargs: values[section, key] if (section, key) in values else original(section, key, *args, **kwargs))
    monkeypatch.setattr(config_manager, "conf_path", str(tmp_path / "Conf"))
    return values


def test_item_round_trip(restream_config):
    item = StreamItem(StreamItem.new_id(), "site", {"name": "Città"}, season="1", episode="0")
    item.save()

    assert StreamItem.load(item.id) == item
    assert item.url == f"http://192.168.1.10:8000/stream/{item.id}/play.m3u8"


@pytest.mark.parametrize("item_id", ["", "../../config", "A" * 32, "0" * 31, "0" * 33])
def test_only_our_ids_reach_the_disk(restream_config, item_id):
    with pytest.raises(RestreamError) as caught:
        StreamItem.load(item_id)
    assert caught.value.status == 404


def test_only_our_strm_of_that_title_is_removed(restream_config, tmp_path):
    folder = tmp_path / "Video" / "Serie"
    folder.mkdir(parents=True)
    ours = "http://192.168.1.10:8000/stream/{}/play.m3u8"
    files = {
        "Serie S01E01.strm": ours.format("a" * 32), "Serie S01E01 [720p].strm": ours.format("b" * 32),
        "Serie S01E02.strm": ours.format("c" * 32), "Serie S01E01 [x].strm": "http://elsewhere/video.mp4",
    }
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    library.remove_strm(str(folder / "Serie S01E01 [1080p].mkv"))

    assert sorted(path.name for path in folder.iterdir()) == ["Serie S01E01 [x].strm", "Serie S01E02.strm"]


def test_library_on_another_place(restream_config, tmp_path):
    restream_config["RESTREAM", "output"] = str(tmp_path / "jellyfin")

    assert library.strm_path(str(tmp_path / "Video" / "Film" / "A.mkv")) == str(tmp_path / "jellyfin" / "Film" / "A.strm")
    assert library.strm_path(str(tmp_path / "elsewhere" / "B.mkv")) == str(tmp_path / "jellyfin" / "B.strm")


def test_subtitle_already_srt_is_kept(tmp_path):
    subtitle = tmp_path / "it-it.srt"
    subtitle.write_text("1\n00:00:01,000 --> 00:00:03,000\nCiao\n", encoding="utf-8")

    assert library._as_srt({"path": str(subtitle)}) == str(subtitle)
    assert "Ciao" in subtitle.read_text(encoding="utf-8")


def test_subtitle_names(tmp_path):
    taken: set[str] = set()
    tracks = [{"language": "it-it_forced"}, {"language": "en-us"}, {"language": "en-gb"}, {"language": "en-gb"}, {"language": "es-es", "sdh": True}]
    names = [Path(library._subtitle_path(str(tmp_path / "Film.strm"), track, taken)).name for track in tracks]

    assert names[0] == "Film.it.forced.srt" and names[1] == "Film.en.srt" and names[4] == "Film.es.sdh.srt"
    assert len(set(names)) == len(names) and all(name.startswith("Film.en-") for name in names[2:4])
