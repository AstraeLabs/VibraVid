"""Titles added to Jellyfin as ``.strm`` and played back through VibraVid, against a fake site on 127.0.0.1 (no real service, no Jellyfin)."""

import json
import os
import re
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "GUI"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django

django.setup()

from django.core.management import call_command
from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler
from django.core.wsgi import get_wsgi_application
from django.test import Client
from searchapp import library_index
from searchapp.views import _shared
from searchapp.views import restream as views

from Test.restream_media import DRM_KEY, FMP4_SEEK_MAJOR, KID, SECONDS, Site, build_site, ffmpeg, ffmpeg_major, ffprobe
from VibraVid.core.downloader import DASH_Downloader, HLS_Downloader, MP4_Downloader
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.restream import StreamItem, session
from VibraVid.restream import items as restream_items
from VibraVid.services._base.tv_download_manager import process_episode_download, process_season_selection
from VibraVid.setup import get_flux_path
from VibraVid.utils import config_manager

SITE = "fakesite"
PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
FILMS = {
    "ts": "/ts/master.m3u8",
    "aes": "/aes/index.m3u8",
    "fmp4": "/fmp4/master.m3u8",
    "single": "/single/index.m3u8",
    "dash": "/dash/index.mpd",
    "dashfile": "/dashfile/index.mpd",
    "mp4": "/mp4/film.mp4",
}
FRAGMENTED = {"fmp4", "single", "dash", "dashfile"}
PROTECTED = {"dash": "/cenc/index.mpd", "hls": "/cenc/index.m3u8"}  # CENC that VibraVid decrypts while streaming
CENC_TRACKS = ("video.mp4", "audio.mp4")  # the files of /cenc
WRONG_KEY = "ff" * 16


def _has_flux() -> bool:
    try:
        path = get_flux_path()
    except Exception:  # noqa: BLE001 - no binary folder at all
        return False
    return bool(path) and Path(str(path)).exists()


def _boxes(data: bytes):
    """``(type, content)`` of the MP4 boxes in ``data``."""
    position = 0
    while position + 8 <= len(data):
        size, kind, header = int.from_bytes(data[position:position + 4], "big"), data[position + 4:position + 8], 8
        if size == 1:
            size, header = int.from_bytes(data[position + 8:position + 16], "big"), 16
        size = size or len(data) - position
        yield kind, data[position + header:position + size]
        position += size


def _ivs_of_every_sample(file: Path) -> bool:
    """Every fragment of ``file`` has one IV per sample. ffmpeg before 9 gets it wrong: none at all, or not as many as the samples."""
    for moof in (content for kind, content in _boxes(file.read_bytes()) if kind == b"moof"):
        for traf in (content for kind, content in _boxes(moof) if kind == b"traf"):
            counts = {b"trun": 0, b"senc": 0}
            for kind, content in _boxes(traf):
                if kind in counts:
                    counts[kind] += int.from_bytes(content[4:8], "big")
            if counts[b"trun"] != counts[b"senc"]:
                return False
    return True


needs_flux = pytest.mark.skipif(not _has_flux(), reason="flux decrypts the protected titles")
SEASON, FIRST_EPISODE = 3, 2  # a season whose numbers are not its positions


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


class FakeApi:
    """A service: every call starts from the title and builds a downloader, as the real ones do."""

    supports_quality_discovery = True
    supports_audio_selection = True

    def __init__(self, site: Site, output: Path):
        self.site, self.output = site, output
        self.calls: list[tuple] = []
        self.prefix = ""
        self.license_calls: list = []
        self.key: str | None = None  # "kid:key" the service hands over by itself

    def get_series_metadata(self, item):
        return []

    def start_download(self, item, season=None, episodes=None):
        self.calls.append((item.url, season, episodes))
        if not season:
            return self._download(item.url, self.output / "Movie" / item.name / f"{item.name}.mkv")

        numbers = [FIRST_EPISODE, FIRST_EPISODE + 1, FIRST_EPISODE + 2]
        season_object = types.SimpleNamespace(number=SEASON)
        scraper = types.SimpleNamespace(
            seasons_manager=types.SimpleNamespace(seasons=[season_object], get_season_by_number=lambda number: season_object),
            getEpisodeSeasons=lambda number: [{"number": n, "name": f"Ep {n}"} for n in numbers],
        )

        def episodes_of(season_number, download_all, episode_selection):
            process_episode_download(season_number, scraper, lambda ep, s, n: self._download(
                f"{item.url}?episode={n}", self.output / "Serie" / item.name / f"S{s:02d}" / f"{item.name} S{s:02d}E{n:02d}.mkv"), download_all, episode_selection)

        process_season_selection(scraper, 1, season, episodes, episodes_of)
        return True

    def _download(self, path, output):
        url = self.site.url + self.prefix + path
        output = str(output)
        if ".mpd" in path:
            return DASH_Downloader(mpd_url=url, output_path=output, license_request_fn=self._license, key=self.key).start()
        if ".mp4" in path:
            return MP4_Downloader(url, output)
        return HLS_Downloader(m3u8_url=url, output_path=output, license_request_fn=self._license, key=self.key).start()

    def _license(self, *args):
        self.license_calls.append(args)
        raise AssertionError("a licence was asked for")


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    return build_site(tmp_path_factory.mktemp("site"))


@pytest.fixture(scope="module")
def gui():
    """The web GUI on a real port, served as ``manage.py runserver`` does."""
    call_command("migrate", verbosity=0, interactive=False)
    server = ThreadedWSGIServer(("127.0.0.1", 0), QuietHandler)
    server.daemon_threads = True
    server.handle_error = lambda *args: None
    server.set_app(get_wsgi_application())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def settings(monkeypatch, tmp_path, gui):
    values = {
        ("RESTREAM", "enabled"): True, ("RESTREAM", "base_url"): gui, ("RESTREAM", "output"): "",
        ("DOWNLOAD", "select_video"): "best", ("DOWNLOAD", "select_audio"): "ita|eng|it|en", ("DOWNLOAD", "select_subtitle"): "all",
        ("OUTPUT", "root_path"): str(tmp_path / "library"), ("REQUESTS", "use_proxy"): False, ("VPN", "node"): "",
    }
    original = config_manager.config.get
    monkeypatch.setattr(config_manager.config, "get", lambda section, key, *args, **kwargs: values[section, key] if (section, key) in values else original(section, key, *args, **kwargs))
    monkeypatch.setattr(config_manager, "conf_path", str(tmp_path / "Conf"))
    monkeypatch.setattr(restream_items, "LOCAL_HOSTS", frozenset())  # the tests do run on 127.0.0.1
    monkeypatch.setattr(session, "_sessions", {})
    yield values
    session.close_all()  # with the temporary folders of the protected titles


@pytest.fixture
def decryptable(media):
    """The CENC title of this ffmpeg can be decrypted, else flux rightly refuses its fragments."""
    if not all(_ivs_of_every_sample(media / "cenc" / name) for name in CENC_TRACKS):
        pytest.skip(f"ffmpeg {ffmpeg_major()} wrote the wrong IVs in the test title")


@pytest.fixture
def site(media):
    running = Site(media)
    yield running
    running.close()


@pytest.fixture
def api(settings, site, tmp_path, monkeypatch):
    fake = FakeApi(site, tmp_path / "library")
    for module in (_shared, views):
        monkeypatch.setattr(module, "get_api", lambda name: fake)
        monkeypatch.setattr(module, "_resolve_persisted_site_options", lambda name: {})
    monkeypatch.setattr(download_tracker, "_persist_history_entry", lambda entry: None)
    monkeypatch.setattr(download_tracker, "history", [])  # what these titles leave in the history stays here
    return fake


def add(name: str, path: str, season=None, episodes=None, **options) -> list[Path]:
    """What the "Add to Jellyfin" button does; returns the ``.strm`` files in the library."""
    payload = {"name": name, "type": "tv" if season else "film", "is_movie": not season, "url": path}
    _shared._run_download_in_thread(SITE, payload, season, episodes, "Serie" if season else "Film", strm=True, _submit=False, **options)()
    return strm_files()


def strm_files() -> list[Path]:
    root = Path(config_manager.config.get("OUTPUT", "root_path"))
    return sorted(root.rglob("*.strm"))


def address(strm: Path) -> str:
    return strm.read_text(encoding="utf-8").strip()


def duration(url: str) -> float:
    return float(ffprobe("-show_entries", "format=duration", "-of", "csv=p=0", url))


def frames(url: str, *before) -> int:
    """Video frames ffmpeg really decodes; any decoding error fails."""
    log = ffmpeg("-xerror", *before, "-i", url, "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-").stderr
    return int(re.findall(r"frame=\s*(\d+)", log)[-1])


# --- adding and playing, for every kind of source ---------------------------------------------------------------------------
@pytest.mark.parametrize("kind", FILMS)
def test_film_is_added_without_downloading_it_and_plays(api, site, kind):
    strm, = add("Film", FILMS[kind])
    url = address(strm)
    fetched = [path for path in site.requests if re.search(r"\.(ts|m4s)(\?|$)", path) and "init" not in path]

    assert strm.name == "Film.strm" and not list(strm.parent.glob("*.mkv"))
    assert url.endswith("play.mp4" if kind == "mp4" else "play.m3u8")
    assert len(fetched) <= 1, fetched  # only the index of the single-file one

    assert duration(url) == pytest.approx(SECONDS, abs=0.2)
    assert frames(url) == SECONDS * 25
    if kind in FRAGMENTED and ffmpeg_major() < FMP4_SEEK_MAJOR:
        pytest.skip(f"ffmpeg {ffmpeg_major()} cannot seek in fMP4 HLS (trac.ffmpeg.org/ticket/7359)")
    assert frames(url, "-ss", SECONDS / 2) == pytest.approx(SECONDS / 2 * 25, abs=26)


def test_the_temporary_folder_is_removed(api):
    strm, = add("Film", FILMS["ts"])

    assert {path.name for path in strm.parent.iterdir()} == {"Film.strm"}


def test_the_player_only_sees_the_chosen_video_and_every_audio(api):
    strm, = add("Film", FILMS["fmp4"])
    streams = json.loads(ffprobe("-show_entries", "stream=codec_type,width:stream_tags=language", "-of", "json", address(strm)))["streams"]

    assert [s["width"] for s in streams if s["codec_type"] == "video"] == [320]
    assert len([s for s in streams if s["codec_type"] == "audio"]) == 2


def test_playlists_never_name_the_site(api, site, gui):
    strm, = add("Film", FILMS["aes"])
    client = Client(HTTP_HOST="localhost")
    path = address(strm).removeprefix(gui)
    master = client.get(path)
    video = client.get(path.replace("play.m3u8", "video.m3u8"))
    text = video.content.decode()

    assert master["Content-Type"] == video["Content-Type"] == PLAYLIST_TYPE
    assert site.url not in master.content.decode() + text
    assert f"IV=0x{5:032x}" in text and 'URI="video/key0.bin"' in text
    assert "#EXT-X-ENDLIST" in text
    assert client.get(path.replace("play.m3u8", "video/key0.bin")).content == bytes(range(16))
    assert client.get(path.replace("play.m3u8", "video/0.ts"))["Content-Type"] == "video/mp2t"


def test_chosen_quality_is_asked_again_at_every_playback(api, site):
    (site.root / "ts" / "low.m3u8").write_text((site.root / "ts" / "index.m3u8").read_text(encoding="utf-8"), encoding="utf-8")
    strm, = add("Film", FILMS["ts"], quality="90p")
    item = StreamItem.load(StreamItem.id_in(str(strm)))
    master = Client(HTTP_HOST="localhost").get(f"/stream/{item.id}/play.m3u8").content.decode()

    assert strm.name == "Film [90p].strm" and item.quality == "90p"
    assert "RESOLUTION=160x90" in master and "320x180" not in master


def test_chosen_audio_is_the_only_one(api):
    strm, = add("Film", FILMS["fmp4"], audio_language="en")
    item = StreamItem.load(StreamItem.id_in(str(strm)))
    master = Client(HTTP_HOST="localhost").get(f"/stream/{item.id}/play.m3u8").content.decode()

    assert re.findall(r'NAME="([^"]+)"', master) == ["English"]


def test_subtitles_are_saved_next_to_it(api):
    strm, = add("Film", FILMS["fmp4"])
    subtitle, = strm.parent.glob("*.srt")

    assert subtitle.name == "Film.it.forced.srt"
    assert "Ciao" in subtitle.read_text(encoding="utf-8")


# --- episodes -----------------------------------------------------------------------------------------------------------------
def test_episodes_reopen_the_same_episode(api, site):
    """Numbers 2, 3, 4: asking for 2 must not give the second of the list."""
    files = add("Serie", "/ts/master.m3u8", str(SEASON), "2,4")
    site.requests.clear()
    response = Client(HTTP_HOST="localhost").get(f"/stream/{StreamItem.id_in(str(files[0]))}/play.m3u8")

    assert [path.name for path in files] == ["Serie S03E02.strm", "Serie S03E04.strm"]
    assert response.status_code == 200
    assert site.asked("master.m3u8") == ["/ts/master.m3u8?episode=2"]


def test_whole_season(api):
    assert len(add("Serie", "/ts/master.m3u8", str(SEASON), "*")) == 3


def test_library_sees_the_episodes_without_reading_them(api, monkeypatch, settings):
    settings["OUTPUT", "serie_folder_name"] = "Serie"
    monkeypatch.setattr(library_index, "_probed_quality", lambda *args: pytest.fail("a .strm was probed"))
    add("Serie", "/ts/master.m3u8", str(SEASON), "2")
    library_index.forget()

    assert library_index.owned_episodes("Serie") == {(SEASON, 2)}
    assert library_index.completed_episodes("Serie") == {(SEASON, 2)}


# --- protected titles ----------------------------------------------------------------------------------------------------------
def last_error() -> str:
    return download_tracker.history[-1].get("error") or ""


def test_protected_title_is_refused_before_any_key(api, site):
    with pytest.raises(RuntimeError, match="protected by"):
        add("Film", "/drm/index.m3u8")

    assert strm_files() == [] and not (Path(config_manager.conf_path) / "restream").exists()
    assert api.license_calls == []
    assert "protected by" in last_error()
    assert not (api.output / "Movie").exists()  # no empty folder for the player to list


def test_protected_file_is_refused(api):
    with pytest.raises(RuntimeError, match="protected by"):
        add("Film", "/drm/film.mp4")

    assert strm_files() == []


def test_title_that_becomes_protected_stops_playing(api, gui):
    strm, = add("Film", FILMS["ts"])
    item = StreamItem.load(StreamItem.id_in(str(strm)))
    item.payload["url"] = "/drm/index.m3u8"
    item.save()
    response = Client(HTTP_HOST="localhost").get(f"/stream/{item.id}/play.m3u8")

    assert response.status_code == 403 and b"protected by" in response.content
    assert api.license_calls == []


@pytest.fixture
def licenses(monkeypatch):
    """The CDM: every license asked through the downloader (the Widevine title) gets the key of the test titles."""
    cdm = types.SimpleNamespace(asked=[], key=DRM_KEY)

    def fetch_keys(self, *_):
        cdm.asked.append(self.mpd_url)
        return [f"{KID}:{cdm.key}"] if cdm.key else []

    monkeypatch.setattr(DASH_Downloader, "_fetch_keys", fetch_keys)
    return cdm


@needs_flux
@pytest.mark.usefixtures("decryptable")
@pytest.mark.parametrize("kind", PROTECTED)
def test_protected_title_plays_decrypted(api, site, gui, kind):
    api.key = f"{KID}:{DRM_KEY}"
    strm, = add("Film", PROTECTED[kind])
    url = address(strm)
    init = Client(HTTP_HOST="localhost").get(url.removeprefix(gui).replace("play.m3u8", "video/init.mp4")).content

    assert b"sinf" not in init and b"encv" not in init  # the player gets a clear track
    assert duration(url) == pytest.approx(SECONDS, abs=0.2)
    assert frames(url) == SECONDS * 25
    if ffmpeg_major() >= FMP4_SEEK_MAJOR:
        assert frames(url, "-ss", SECONDS / 2) == pytest.approx(SECONDS / 2 * 25, abs=26)


@needs_flux
@pytest.mark.usefixtures("decryptable")
def test_keys_are_asked_at_the_first_playback_only(api, licenses):
    strm, = add("Film", "/cenc/widevine.mpd")

    assert licenses.asked == []  # adding a title asks for no license
    assert frames(address(strm)) == SECONDS * 25
    assert len(licenses.asked) == 1  # one for the whole playback, however many fragments


@needs_flux
def test_protected_title_without_a_key(api, licenses):
    licenses.key = None
    strm, = add("Film", "/cenc/widevine.mpd")  # added: the key is asked when it plays
    response = Client(HTTP_HOST="localhost").get(f"/stream/{StreamItem.id_in(str(strm))}/play.m3u8")

    assert response.status_code == 403
    assert response.content.decode() == session.NO_KEY


@needs_flux
@pytest.mark.usefixtures("decryptable")
def test_wrong_key(api, gui):
    api.key = f"{KID}:{WRONG_KEY}"
    strm, = add("Film", PROTECTED["dash"])
    path = address(strm).removeprefix(gui)
    client = Client(HTTP_HOST="localhost")

    assert client.get(path).status_code == 200  # the playlists do not need the key
    response = client.get(path.replace("play.m3u8", "video/0.m4s"))
    assert response.status_code == 502 and b"key of this title is wrong" in response.content


@needs_flux
@pytest.mark.usefixtures("decryptable")
def test_closing_a_session_removes_its_files(api, gui):
    api.key = f"{KID}:{DRM_KEY}"
    strm, = add("Film", PROTECTED["dash"])
    item_id = StreamItem.id_in(str(strm))
    assert Client(HTTP_HOST="localhost").get(f"/stream/{item_id}/video/1.m4s").status_code == 200
    playing = session._sessions[item_id]
    folder = playing._folder

    assert folder is not None and folder.exists()
    session.forget_session(item_id)
    assert not folder.exists()


# --- sessions -------------------------------------------------------------------------------------------------------------------
def test_many_requests_ask_the_service_once(api):
    strm, = add("Film", FILMS["fmp4"])
    api.calls.clear()
    path = f"/stream/{StreamItem.id_in(str(strm))}/"
    codes = []
    threads = [threading.Thread(target=lambda name=name: codes.append(Client(HTTP_HOST="localhost").get(path + name).status_code))
               for name in ("play.m3u8", "video.m3u8", "audio1.m3u8", "video/0.m4s", "video/init.mp4") * 3]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert codes == [200] * 15
    assert len(api.calls) == 1


def test_expired_links_are_renewed_once(api, site, monkeypatch):
    monkeypatch.setattr(session, "RENEW_PAUSE", 0.0)
    api.prefix = "/v/1"
    strm, = add("Film", FILMS["ts"])
    client = Client(HTTP_HOST="localhost")
    path = f"/stream/{StreamItem.id_in(str(strm))}/"
    before = client.get(path + "video/3.ts").content
    api.calls.clear()
    api.prefix = "/v/2"
    site.expired.add("/v/1")

    assert client.get(path + "video/3.ts").content == before
    assert client.get(path + "video/4.ts").status_code == 200
    assert len(api.calls) == 1


def test_removed_title_does_not_hammer_the_service(api, site):
    strm, = add("Film", FILMS["ts"])
    site.expired.add("/")
    api.calls.clear()
    client = Client(HTTP_HOST="localhost")
    codes = [client.get(f"/stream/{StreamItem.id_in(str(strm))}/play.m3u8").status_code for _ in range(5)]

    assert all(code >= 400 for code in codes)
    assert len(api.calls) == 1


def test_playing_does_not_show_up_as_a_download(api):
    strm, = add("Film", FILMS["ts"])
    Client(HTTP_HOST="localhost").get(f"/stream/{StreamItem.id_in(str(strm))}/play.m3u8")

    assert download_tracker.get_active_downloads() == []


# --- the single file ------------------------------------------------------------------------------------------------------------
def test_mp4_ranges(api, site):
    strm, = add("Film", FILMS["mp4"])
    content = (site.root / "mp4" / "film.mp4").read_bytes()
    client = Client(HTTP_HOST="localhost")
    path = f"/stream/{StreamItem.id_in(str(strm))}/play.mp4"

    def get(value=None, method="get"):
        response = getattr(client, method)(path, **({"HTTP_RANGE": value} if value else {}))
        return response, b"".join(response.streaming_content) if response.streaming else response.content

    whole, body = get()
    assert whole.status_code == 200 and body == content and whole["Content-Length"] == str(len(content))
    part, body = get("bytes=100-299")
    assert part.status_code == 206 and body == content[100:300] and part["Content-Range"] == f"bytes 100-299/{len(content)}"
    _, body = get("bytes=-50")
    assert body == content[-50:]
    _, body = get(f"bytes={len(content) - 10}-")
    assert body == content[-10:]
    assert get(f"bytes={len(content)}-")[0].status_code == get("bytes=-0")[0].status_code == 416
    head, body = get("bytes=0-", "head")
    assert head.status_code == 206 and body == b"" and head["Content-Length"] == str(len(content))


# --- the library file -------------------------------------------------------------------------------------------------------------
def test_adding_again_keeps_the_address(api):
    first, = add("Film", FILMS["ts"])
    known = address(first)
    second, = add("Film", FILMS["fmp4"])

    assert address(second) == known
    assert StreamItem.load(StreamItem.id_in(str(second))).payload["url"] == FILMS["fmp4"]


def test_downloading_the_title_later_replaces_the_strm(api):
    strm, = add("Film", FILMS["ts"])
    item_id = StreamItem.id_in(str(strm))
    payload = {"name": "Film", "type": "film", "is_movie": True, "url": FILMS["ts"]}
    _shared._run_download_in_thread(SITE, payload, None, None, "Film", _submit=False)()

    assert [path.suffix for path in strm.parent.iterdir() if path.name.startswith("Film")] == [f".{config_manager.config.get('PROCESS', 'extension')}"]
    with pytest.raises(restream_items.RestreamError):
        StreamItem.load(item_id)


def test_a_downloaded_title_gets_no_strm(api):
    folder = api.output / "Movie" / "Film"
    folder.mkdir(parents=True)
    (folder / f"Film.{config_manager.config.get('PROCESS', 'extension')}").write_bytes(b"video")

    assert add("Film", FILMS["ts"]) == []


def test_separate_folder_keeps_the_layout(api, settings, tmp_path):
    settings["RESTREAM", "output"] = str(tmp_path / "jellyfin")
    add("Film", FILMS["ts"])

    assert (tmp_path / "jellyfin" / "Movie" / "Film" / "Film.strm").is_file()
    assert not (tmp_path / "library").exists()


# --- access and pages -------------------------------------------------------------------------------------------------------------
def test_player_needs_no_login_but_everything_else_does(api, monkeypatch):
    strm, = add("Film", FILMS["ts"])
    monkeypatch.setenv("VIBRAVID_USERNAME", "user")
    monkeypatch.setenv("VIBRAVID_PASSWORD", "password")
    client = Client(HTTP_HOST="localhost")

    assert client.get(f"/stream/{StreamItem.id_in(str(strm))}/play.m3u8").status_code == 200
    assert client.get("/downloads/").status_code == 302


@pytest.mark.parametrize("path", ["f" * 32 + "/play.m3u8", "1/play.m3u8", "login/play.mp4"])
def test_unknown_title(api, path):
    assert Client(HTTP_HOST="localhost").get(f"/stream/{path}").status_code == 404


def test_unknown_track_and_segment(api):
    strm, = add("Film", FILMS["ts"])
    path = f"/stream/{StreamItem.id_in(str(strm))}/"
    client = Client(HTTP_HOST="localhost")

    for name in ("audio9.m3u8", "video/999.ts", "video/init.mp4", "video/key0.bin", "play.mp4"):
        assert client.get(path + name).status_code == 404, name
    assert client.post(path + "play.m3u8").status_code == 405


def test_switched_off(api, settings):
    strm, = add("Film", FILMS["ts"])
    settings["RESTREAM", "enabled"] = False

    assert Client(HTTP_HOST="localhost").get(f"/stream/{StreamItem.id_in(str(strm))}/play.m3u8").status_code == 404


@pytest.mark.parametrize("on", [True, False])
def test_buttons_are_shown_only_when_it_is_on(settings, on):
    from django.template.loader import render_to_string
    from django.test import RequestFactory

    settings["RESTREAM", "enabled"] = on
    request = RequestFactory().get("/")
    season = types.SimpleNamespace(number=1, episode_count=1, episodes=[types.SimpleNamespace(number=1, name="Uno")], owned_count=0, missing_count=1)
    series = {"name": "Serie", "source_alias": SITE, "item_payload": "{}", "is_album": False}
    results = [{"display_title": "Film", "display_type": "Film", "media_kind": "movie", "filter_group": "movie", "is_movie": True, "source_alias": SITE, "payload_json": "{}"}]
    series_page = render_to_string("searchapp/cinema_series.html", {"series": series, "seasons": [season]}, request)
    results_page = render_to_string("searchapp/cinema_results.html", {"results": results, "query": "x"}, request)

    assert (series_page.count("data-strm"), 'id="cn-seasons-strm"' in series_page) == ((3, True) if on else (0, False))
    assert results_page.count("data-strm") == (1 if on else 0)
    assert ("jellyfin.js" in results_page) is on


@pytest.mark.parametrize("values, message", [
    ({"base_url": ""}, "Set base_url"),
    ({"base_url": "http://localhost:8000"}, "cannot reach"),
    ({"base_url": "192.168.1.10:8000"}, "not a web address"),
    ({"enabled": False}, "is off"),
])
def test_wrong_setup_is_explained_when_adding(settings, monkeypatch, values, message):
    monkeypatch.setattr(restream_items, "LOCAL_HOSTS", frozenset({"localhost"}))
    monkeypatch.setattr(_shared, "_submit_download_task", lambda task: pytest.fail("started anyway"))
    settings.update({("RESTREAM", key): value for key, value in values.items()})
    payload = json.dumps({"name": "Film", "type": "film", "is_movie": True})
    response = Client(HTTP_HOST="localhost").post("/download/", {"source_alias": SITE, "item_payload": payload, "strm": "on"}, follow=True)

    assert message in response.content.decode()


def test_address_django_would_refuse(settings):
    from django.test import override_settings

    with override_settings(ALLOWED_HOSTS=["vibravid"]):
        assert "ALLOWED_HOSTS" in _shared._strm_problem({"type": "film"})


def test_only_films_and_series(settings):
    assert "Only films" in _shared._strm_problem({"type": "song"})
    assert _shared._strm_problem({"type": "tv"}) is None


def test_context_is_restored(api):
    add("Film", FILMS["ts"])

    assert context_tracker.strm is None and context_tracker.capture_streams is None and not context_tracker.exact_episode
