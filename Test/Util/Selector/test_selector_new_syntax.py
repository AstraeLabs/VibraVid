# 03.08.26
# ruff: noqa: E402

import sys
from pathlib import Path


workspace_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(workspace_root))


from mock_streams import (
    create_audio_streams_example1,
    create_audio_streams_example2,
    create_audio_streams_with_regions,
)
from VibraVid.core.utils.selector import FilterSpec, StreamSelector


def _selected_audio(streams):
    return [s for s in streams if s.type == "audio" and s.selected]


def test_short_key_video_native_syntax():
    spec = FilterSpec.parse("r=1080:c=hvc1:f=best", "video")
    assert spec.res == "1080"
    assert spec.codec == "hvc1"
    assert spec.explicit_fallback is True


def test_short_key_audio_native_syntax():
    spec = FilterSpec.parse("l=ita:c=aac:f=best", "audio")
    assert spec.langs == "ita"
    assert spec.codec == "aac"


def test_short_key_bitrate_and_id():
    spec = FilterSpec.parse("b=1000-8000:f=best", "video")
    assert (spec.bitrate_min, spec.bitrate_max) == (1000, 8000)

    spec_id = FilterSpec.parse("i=audio_128k_en:f=best", "audio")
    assert spec_id.id == "audio_128k_en"


def test_long_native_keys_are_also_recognized():
    spec = FilterSpec.parse("res=1080:codecs=hvc1:for=best", "video")
    assert spec.res == "1080"
    assert spec.codec == "hvc1"
    assert spec.extra == {}


def test_lang_alias_for_l_native_key():
    spec = FilterSpec.parse("lang='ita|eng|Ita|Eng|it|en'", "subtitle")
    assert spec.langs == "ita|eng|Ita|Eng|it|en"
    assert spec.extra == {}


def test_unrecognized_native_key_still_falls_back_to_extra():
    spec = FilterSpec.parse("bogus=1080", "video")
    assert spec.extra == {"bogus": "1080"}


def test_two_letter_code_matches_three_letter_tagged_stream():
    for video_filter in ("it", "l=it", "l=it:f=best"):
        streams = create_audio_streams_example1()
        StreamSelector("false", video_filter, "false").apply(streams)
        sel = _selected_audio(streams)
        assert len(sel) == 1, f"{video_filter!r} should select exactly one Italian track"
        assert sel[0].resolved_language == "it-IT", f"{video_filter!r} should match the ita/it-IT stream"


def test_pipe_list_still_resolves_short_code():
    streams = create_audio_streams_example1()
    StreamSelector("false", "ita|it", "false").apply(streams)
    sel = _selected_audio(streams)
    assert len(sel) == 1
    assert sel[0].resolved_language == "it-IT"


def test_region_specific_locale_disambiguates_same_base_language():
    streams = create_audio_streams_with_regions()
    StreamSelector("false", "en-au", "false").apply(streams)
    sel = _selected_audio(streams)
    assert len(sel) == 1
    assert sel[0].id == "a_au"

    streams = create_audio_streams_with_regions()
    StreamSelector("false", "l=en-au", "false").apply(streams)
    sel = _selected_audio(streams)
    assert len(sel) == 1
    assert sel[0].id == "a_au"


def test_generic_base_code_matches_any_region_variant():
    streams = create_audio_streams_with_regions()
    StreamSelector("false", "en", "false").apply(streams)
    sel = _selected_audio(streams)
    assert len(sel) == 1
    assert sel[0].id in ("a_us", "a_au")


def test_bare_resolution_unchanged():
    spec = FilterSpec.parse("1920", "video")
    assert spec.res == "1920"
    assert spec.codec is None


def test_pipe_language_list_unchanged():
    spec = FilterSpec.parse("ita|it", "audio")
    assert spec.langs == "ita|it"


def test_bare_comma_is_still_primary_codec_split_not_a_language_list():
    spec = FilterSpec.parse("it,en", "audio")
    assert spec.langs == "it"
    assert spec.codec == "en"

    multi = FilterSpec.parse("it|en", "audio")
    assert multi.langs == "it|en"
    assert multi.codec is None


def test_audio_slot_first_priority_wins_even_if_lower_slot_also_present():
    # example1 has both ita and eng available -- slot 1 (ita) must win, eng untouched.
    streams = create_audio_streams_example1()
    StreamSelector("false", "1ita|2eng", "false").apply(streams)
    sel = _selected_audio(streams)
    assert sel, "expected at least one selected audio stream"
    assert all(s.language == "ita" for s in sel)


def test_audio_slot_falls_through_to_next_slot_when_first_absent():
    # example2 only has eng -- slot 1 (ita) has no match, slot 2 (eng) must win.
    streams = create_audio_streams_example2()
    StreamSelector("false", "1ita|2eng", "false").apply(streams)
    sel = _selected_audio(streams)
    assert sel, "expected at least one selected audio stream"
    assert all(s.language == "eng" for s in sel)


def test_audio_slot_no_match_skips_whole_download():
    # Only "fra" present -- neither slot 1 (ita) nor slot 2 (eng) matches anything.
    streams = [s for s in create_audio_streams_example1() if s.language == "fra"]
    selector = StreamSelector("false", "1ita|2eng", "false")
    selector.apply(streams)
    sel = _selected_audio(streams)
    assert sel == []
    assert selector.no_match is True


def test_audio_slot_multi_select_within_same_slot():
    # ita and fra both listed in slot 1 -- both present in example1, both should be selected together.
    streams = create_audio_streams_example1()
    StreamSelector("false", "1ita|1fra", "false").apply(streams)
    sel = _selected_audio(streams)
    langs = {s.language for s in sel}
    assert langs == {"ita", "fra"}


def test_audio_no_slot_prefix_keeps_legacy_multi_select_behavior():
    # No numeric prefix at all -- must behave exactly like before: all listed
    # languages that are present get selected together, no exclusive priority.
    streams = create_audio_streams_example1()
    StreamSelector("false", "ita|eng", "false").apply(streams)
    sel = _selected_audio(streams)
    langs = {s.language for s in sel}
    assert langs == {"ita", "eng"}


def test_audio_default_combined_with_language():
    # "default|eng" selects both the stream flagged default=True (original language) and eng,
    # while never selecting an Audio Description track even if marked default.
    streams = create_audio_streams_example1()
    for s in streams:
        s.default = (s.language == "fra")
        s.is_ad = False

    StreamSelector("false", "default|eng", "false").apply(streams)
    sel = _selected_audio(streams)
    assert {s.language for s in sel} == {"fra", "eng"}

    # Slotted priority "1default|2eng" picks default first when present.
    streams2 = create_audio_streams_example1()
    for s in streams2:
        s.default = (s.language == "fra")
        s.is_ad = False
    StreamSelector("false", "1default|2eng", "false").apply(streams2)
    assert {s.language for s in _selected_audio(streams2)} == {"fra"}


def test_audio_ad_combined_and_default_ad_and_subtitle_default():
    from types import SimpleNamespace

    def _mk_audio(sid, lang, br, *, default=False, is_ad=False):
        return SimpleNamespace(
            type="audio", id=sid, language=lang, resolved_language=lang,
            codecs="ec-3", bitrate=br, channels="5.1", default=default, is_ad=is_ad, selected=False,
        )

    def _mk_sub(sid, lang, *, default=False, forced=False, cc=False):
        return SimpleNamespace(
            type="subtitle", id=sid, language=lang, resolved_language=lang,
            codecs="ttml", format="ttml", default=default, forced=forced,
            is_cc=cc, is_sdh=cc, is_hi=False, segments=[{"url": "u"}], playlist_url=None, selected=False,
        )

    def _run_audio(filt):
        tracks = [
            _mk_audio("a1", "it", 640000),
            _mk_audio("a2", "it", 640000, is_ad=True),
            _mk_audio("a3", "es-419", 640000, default=True),
            _mk_audio("a4", "es-419", 640000, default=True, is_ad=True),
            _mk_audio("a5", "en", 640000),
            _mk_audio("a6", "en", 640000, is_ad=True),
        ]
        StreamSelector("false", filt, "false").apply(tracks)
        return {(s.language, s.is_ad) for s in tracks if s.selected}

    # Plain "ita|eng" and "default|eng" never pick AD
    assert _run_audio("ita|eng") == {("it", False), ("en", False)}
    assert _run_audio("default|eng") == {("es-419", False), ("en", False)}
    # Combined normal + AD on same language or different language
    assert _run_audio("ita|ita_ad") == {("it", False), ("it", True)}
    assert _run_audio("ita|eng_ad") == {("it", False), ("en", True)}
    assert _run_audio("default|default_ad") == {("es-419", False), ("es-419", True)}
    assert _run_audio("default_ad") == {("es-419", True)}

    # Subtitles: default|eng, default_cc, eng_normal, eng_cc
    def _run_sub(filt):
        subs = [
            _mk_sub("s1", "es-419", default=True),
            _mk_sub("s2", "es-419", default=True, cc=True),
            _mk_sub("s3", "en"),
            _mk_sub("s4", "en", cc=True),
            _mk_sub("s5", "it", forced=True),
        ]
        StreamSelector("false", "false", filt).apply(subs)
        return {(s.language, s.is_cc, s.forced) for s in subs if s.selected}

    assert _run_sub("default_normal|eng_cc") == {("es-419", False, False), ("en", True, False)}
    assert _run_sub("default_cc|ita_forced") == {("es-419", True, False), ("it", False, True)}
