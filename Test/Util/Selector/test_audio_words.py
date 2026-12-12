# 13.12.26
# ruff: noqa: E402

import sys
from pathlib import Path


workspace_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(workspace_root))


import pytest
from mock_streams import MockStream
from VibraVid.core.utils.selector import StreamSelector, filter_language_order, tag_matches_filter


def _pool():
    """ita and eng have a main audio and an audio description (with a higher bitrate); fra has only a description."""
    return [
        MockStream(type="audio", language="ita", resolved_language="it-IT", bitrate=128_000, id="ita-main"),
        MockStream(type="audio", language="ita", resolved_language="it-IT", bitrate=192_000, is_ad=True, id="ita-ad"),
        MockStream(type="audio", language="eng", resolved_language="en-US", bitrate=128_000, id="eng-main"),
        MockStream(type="audio", language="eng", resolved_language="en-US", bitrate=96_000, is_ad=True, id="eng-ad"),
        MockStream(type="audio", language="fra", resolved_language="fr-FR", bitrate=96_000, is_ad=True, id="fra-ad"),
    ]


def _ids(streams):
    return {s.id for s in streams if s.type == "audio" and s.selected}


def _select(value, streams=None, strict=False):
    streams = _pool() if streams is None else streams
    selector = StreamSelector("false", value, "false", strict_no_match=strict)
    selector.apply(streams)
    return streams, selector


@pytest.mark.parametrize(
    "value,expected",
    [
        ("ad", {"ita-ad", "eng-ad", "fra-ad"}),
        ("normal", {"ita-main", "eng-main"}),
        ("ita_normal", {"ita-main"}),
        ("ita_ad", {"ita-ad"}),
        ("ita;ad", {"ita-main", "ita-ad", "eng-ad", "fra-ad"}),
        ("1deu_ad|2ad", {"ita-ad", "eng-ad", "fra-ad"}),
        ("normal,AAC", {"ita-main", "eng-main"}),
        # unchanged: a plain language takes the main audio, "best" the description only where there is nothing else
        ("ita", {"ita-main"}),
        ("best", {"ita-main", "eng-main", "fra-ad"}),
    ],
)
def test_audio_words(value, expected):
    streams = _pool()
    for s in streams:
        s.codecs = "mp4a.40.2"
    streams, _ = _select(value, streams)
    assert _ids(streams) == expected


def test_ad_without_any_description_falls_back_to_best_or_skips_in_strict_mode():
    main_only = [MockStream(type="audio", language="ita", resolved_language="it-IT", bitrate=128_000, id="ita-main")]
    streams, selector = _select("ad", main_only)
    assert _ids(streams) == {"ita-main"}
    assert selector.no_match is False

    streams, selector = _select("ad", [MockStream(type="audio", language="ita", resolved_language="it-IT", bitrate=128_000, id="ita-main")], strict=True)
    assert _ids(streams) == set()
    assert selector.no_match is True


def test_the_audio_words_name_no_language():
    assert filter_language_order("ita_normal|ad|eng", "audio") == ["ita", "eng"]
    assert filter_language_order("normal", "audio") == []
    assert filter_language_order("ita_ad", "audio") == ["ita_ad"]
    assert filter_language_order("ita_normal|ad", "audio", keep_words=True) == ["ita_normal", "ad"]
    # subtitles keep their flag words: they rank the tracks
    assert filter_language_order("forced|ita", "subtitle") == ["forced", "ita"]


@pytest.mark.parametrize(
    "value,language,expected",
    [
        ("ad", "ita_ad", True),
        ("ad", "ita", False),
        ("normal", "ita", True),
        ("normal", "ita_ad", False),
        ("ita_normal", "it", True),
        ("ita_normal", "ita_ad", False),
        ("ita_ad", "ita", False),
        ("ita_ad", "it_ad", True),
        ("ita|eng", "en-US", True),
        ("ita", "en", False),
        ("ca-ad", "ca-AD", True),
    ],
)
def test_an_external_audio_track_is_matched_by_the_audio_words(value, language, expected):
    assert tag_matches_filter(value, "audio", language) is expected
