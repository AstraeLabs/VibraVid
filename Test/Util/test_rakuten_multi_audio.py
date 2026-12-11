# 09.12.26

import pytest

from VibraVid.core.manifest.mpd import DashParser
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.selector import StreamSelector
from VibraVid.services.rakutentv import client as api
from VibraVid.services.rakutentv import downloader as rakuten
from VibraVid.services.rakutentv.manifest_builder import add_audio
from VibraVid.utils import config_manager

MPD_URL = "https://cdn.a/x/manifest.mpd"
ALL = ["ITA", "ENG", "SPA"]


def _detail(*audio: str, subtitles: tuple = ()) -> dict:
    stream = {"audio_languages": [{"id": code} for code in audio], "subtitle_languages": [{"id": code} for code in subtitles]}
    return {"view_options": {"public": {"streams": [stream, stream]}}}


def _mpd(base: str, lang: str) -> str:
    return (
        f'<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT60S"><BaseURL>{base}</BaseURL><Period>'
        '<AdaptationSet mimeType="video/mp4"><Representation id="v1" codecs="avc1.640028" bandwidth="5000000" width="1920" height="1080">'
        "<BaseURL>video.mp4?token=v</BaseURL></Representation></AdaptationSet>"
        f'<AdaptationSet mimeType="audio/mp4" lang="{lang}"><Representation id="a-{lang}" codecs="mp4a.40.2" bandwidth="128000">'
        f"<BaseURL>audio-{lang}.mp4?token={lang}</BaseURL></Representation></AdaptationSet>"
        "</Period></MPD>"
    )


def _streams(mpd: str) -> list:
    parser = DashParser(MPD_URL, content=mpd)
    parser.fetch_manifest()
    return parser.parse_streams()


@pytest.fixture
def selection():
    previous = (context_tracker.audio_filter, context_tracker.site_options)

    def _set(audio_filter=None, audio_lang=None, select_audio=""):
        context_tracker.audio_filter = audio_filter
        context_tracker.site_options = {"audio_lang": audio_lang} if audio_lang else {}
        config_manager.config.set_run_override("DOWNLOAD", "select_audio", select_audio)
    yield _set
    context_tracker.audio_filter, context_tracker.site_options = previous
    config_manager.config.clear_run_override("DOWNLOAD", "select_audio")


def test_the_offered_languages_come_once_with_the_market_one_first():
    detail = _detail("ENG", "ITA", "SPA", subtitles=("ENG", "ITA"))
    assert api.audio_languages("it", detail) == ["ITA", "ENG", "SPA"]
    assert api.audio_languages("es", detail) == ["SPA", "ENG", "ITA"]
    assert api.subtitle_languages("it", detail) == ["ITA", "ENG"]
    assert api.audio_languages("it", None) == ["ITA"] and api.subtitle_languages("it", None) == []


@pytest.mark.parametrize(
    ("audio_filter", "audio_lang", "select_audio", "expected"),
    [
        ("all", None, "", ALL),  # GUI "all": the market language first
        ("en|it", None, "", ["ENG", "ITA"]),  # GUI languages, in their order
        ("fr", None, "", ALL),  # none offered: every one, the selector decides
        (None, "eng", "ita|eng", ["ENG"]),  # --audio-lang: exactly that one
        (None, None, "ita|eng", ["ITA", "ENG"]),  # DOWNLOAD.select_audio
        (None, None, "all", ALL),
        (None, None, "false", ["ITA"]),  # no language named: the main stream is enough
        (None, None, "best", ["ITA"]),
        (None, None, ",AAC", ["ITA"]),
        (None, None, "c=aac:f=all", ALL),
        (None, None, "eng,EAC3;ita,AAC", ["ENG", "ITA"]),
        (None, None, "1ita|2eng", ["ITA", "ENG"]),
    ],
)
def test_the_languages_to_ask_for(selection, audio_filter, audio_lang, select_audio, expected):
    selection(audio_filter, audio_lang, select_audio)
    assert rakuten._audio_languages("it", _detail("ENG", "ITA", "SPA")) == expected


def test_a_title_without_the_market_language_is_asked_in_its_own(selection):
    selection(select_audio="ita|eng")
    assert rakuten._audio_languages("it", _detail("KOR")) == ["KOR"]


def test_the_other_audio_keeps_its_own_base_url():
    urls = {s.language: s.segments[-1].url for s in _streams(add_audio(_mpd("https://cdn.a/x/", "ita"), _mpd("https://cdn.b/y/", "eng"))) if s.type == "audio"}
    assert urls == {"ita": "https://cdn.a/x/audio-ita.mp4?token=ita", "eng": "https://cdn.b/y/audio-eng.mp4?token=eng"}


def test_one_manifest_with_every_language_that_answers(selection, monkeypatch, capsys):
    asked = []

    def request(content_id, content_type, language, *_args, **_kwargs):
        asked.append(language)
        if language == "SPA":
            raise RuntimeError("HTTP Error 400")
        return {"url": language, "id": f"stream-{language}"}

    monkeypatch.setattr(api, "get_avod_streaming", request)
    monkeypatch.setattr(api, "get_mpd_text", lambda url: _mpd("https://cdn.a/x/", url.lower()))
    selection(select_audio="ita|spa|eng")
    stream, mpd = rakuten._request_title("avod", "id", "movies", "it", _detail(*ALL))
    streams = _streams(mpd)

    assert asked == ["ITA", "SPA", "ENG"] and stream["id"] == "stream-ITA"
    assert "Audio SPA not available" in capsys.readouterr().out
    assert len([s for s in streams if s.type == "video"]) == 1  # the video only once
    StreamSelector("best", "ita|eng", "false").apply(streams)
    assert [s.language for s in streams if s.type == "audio" and s.selected] == ["ita", "eng"]


def test_the_main_language_failing_is_an_error(selection, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("no_active_right")

    monkeypatch.setattr(api, "get_avod_streaming", fail)
    selection(select_audio="ita|eng")
    with pytest.raises(RuntimeError, match="no_active_right"):
        rakuten._request_title("avod", "id", "movies", "it", _detail(*ALL))


class _Response:
    status_code = 400

    def __init__(self, code):
        self.code = code

    def json(self):
        return {"errors": [{"code": self.code, "message": "refused"}]}


class _Client:
    def __init__(self, code):
        self.code = code

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def post(self, *_args, **_kwargs):
        return _Response(self.code)


def test_a_refused_request_tells_rakutens_own_code(monkeypatch):
    monkeypatch.setattr(api, "create_client", lambda **_kwargs: _Client("error.geo_market_not_allowed_for_user_market"))
    with pytest.raises(RuntimeError, match="HTTP 400 error.geo_market_not_allowed_for_user_market: refused"):
        api._post_json("https://api/x", {})


def test_refused_subtitles_are_asked_again_in_a_listed_language(selection, monkeypatch):
    asked = []

    def request(*_args, subtitle_language="MIS", **_kwargs):
        asked.append(subtitle_language)
        if subtitle_language == "MIS":
            raise RuntimeError("HTTP 400 error.view_option.invalid.subtitle_language: refused")
        return {"url": "x"}

    monkeypatch.setattr(api, "get_avod_streaming", request)
    selection()
    assert rakuten._request_stream("avod", ("id",), "it", _detail("ITA", subtitles=("ITA",))) == {"url": "x"}
    assert asked == ["MIS", "ITA"]


@pytest.mark.parametrize(("labels", "expected"), [({"languages": [{"id": "ENG"}]}, "ENG"), ({}, "ITA")])
def test_a_live_channel_is_asked_in_the_language_it_declares(monkeypatch, labels, expected):
    bodies = []
    monkeypatch.setattr(api, "classification_id", lambda _market: "36")
    monkeypatch.setattr(api, "get_live_detail", lambda *_args: {"labels": labels})
    monkeypatch.setattr(api, "_post_json", lambda _url, body, _params: bodies.append(body) or {"data": {"stream_infos": [{"url": "x"}]}})
    assert api.get_live_streaming("channel", market="it") == {"url": "x"}
    assert bodies[0]["audio_language"] == expected
