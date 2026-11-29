# 15.09.26

from VibraVid.core.muxing.helper.sub.disposition import (
    SubtitleDispositionInfo,
    build_subtitle_disposition_args,
    disposition_lang_matches,
)


def _info(language="", forced=False, sdh=False, cc=False):
    return SubtitleDispositionInfo(language=language, forced=forced, sdh=sdh, cc=cc)


def test_plain_tracks_only_reset_to_zero():
    args = build_subtitle_disposition_args([_info("en-us"), _info("it-it")])
    assert args == ["-disposition:s:0", "0", "-disposition:s:1", "0"]


def test_language_suffix_fallback_sets_forced_and_hi():
    # same 3-track scenario observed in the streaming-mux fast-path bug (log 20260915_104421.log)
    args = build_subtitle_disposition_args(
        [_info("en-us_sdh"), _info("it-it"), _info("it-it_forced")]
    )
    assert args == [
        "-disposition:s:0", "0",
        "-disposition:s:1", "0",
        "-disposition:s:2", "0",
        "-disposition:s:0", "hearing_impaired",
        "-disposition:s:2", "forced",
    ]


def test_explicit_booleans_set_forced_and_hi_without_suffix():
    args = build_subtitle_disposition_args([_info("en-us", forced=True, sdh=True)])
    assert args == ["-disposition:s:0", "0", "-disposition:s:0", "forced+hearing_impaired"]


def test_cc_flag_maps_to_hearing_impaired():
    args = build_subtitle_disposition_args([_info("en-us", cc=True)])
    assert args == ["-disposition:s:0", "0", "-disposition:s:0", "hearing_impaired"]


def test_config_driven_default_language_overrides_first_match():
    args = build_subtitle_disposition_args(
        [_info("en-us_sdh"), _info("it-it"), _info("it-it_forced")],
        "ita_forced",
    )
    assert args[-2:] == ["-disposition:s:2", "default+forced"]


def test_config_driven_default_only_applies_to_first_match():
    args = build_subtitle_disposition_args(
        [_info("it-it"), _info("it-it")],
        "ita",
    )
    assert args.count("default") == 1


def test_no_config_lang_skips_passo_3():
    args = build_subtitle_disposition_args([_info("it-it")], "")
    assert "default" not in args


def test_empty_tracks_returns_no_args():
    assert build_subtitle_disposition_args([]) == []


def test_disposition_lang_matches_requires_both_values():
    assert disposition_lang_matches("", "ita") is False
    assert disposition_lang_matches("it-it", "") is False


def test_disposition_lang_matches_respects_flag_subset():
    assert disposition_lang_matches("it-it_forced", "ita_forced") is True
    assert disposition_lang_matches("it-it", "ita_forced") is False


# ── PROCESS.default_subtitle_type ────────────────────────────────────────────

from VibraVid.core.muxing.helper.sub.disposition import find_default_subtitle, parse_default_subtitle_types  # noqa: E402


def test_types_parse_in_order_with_aliases_and_unknown_words():
    assert parse_default_subtitle_types("normal, cc, forced") == (["normal", "sdh", "forced"], [])
    assert parse_default_subtitle_types(["SDH", "full", "bogus"]) == (["sdh", "normal"], ["bogus"])
    assert parse_default_subtitle_types("") == ([], [])
    assert parse_default_subtitle_types(None) == ([], [])


def test_no_types_keeps_the_language_rule():
    tracks = [_info("en-us"), _info("it-it_forced"), _info("it-it")]
    assert find_default_subtitle(tracks, "ita_forced", types=[]) == 1
    assert find_default_subtitle(tracks, "", types=[]) is None


def test_first_type_that_the_title_has_wins():
    tracks = [_info("it-it_forced"), _info("it-it_sdh"), _info("it-it")]
    assert find_default_subtitle(tracks, "ita", types=["normal", "sdh"]) == 2
    assert find_default_subtitle(tracks, "ita", types=["sdh", "normal"]) == 1
    assert find_default_subtitle([_info("it-it_forced"), _info("it-it_sdh")], "ita", types=["normal", "sdh"]) == 1


def test_with_a_language_only_its_tracks_count_and_the_first_is_the_fallback():
    tracks = [_info("en-us"), _info("it-it_sdh")]
    assert find_default_subtitle(tracks, "ita", types=["normal"]) == 1


def test_without_a_language_a_forced_track_counts_only_in_the_audio_language():
    tracks = [_info("en-us_forced"), _info("it-it_forced"), _info("en-us")]
    assert find_default_subtitle(tracks, "", types=["forced"], audio_lang="ita") == 1
    assert find_default_subtitle(tracks, "", types=["forced"], audio_lang="") is None
    assert find_default_subtitle(tracks, "", types=["forced", "normal"], audio_lang="jpn") == 2


def test_the_chosen_track_keeps_its_own_flags():
    args = build_subtitle_disposition_args([_info("it-it"), _info("it-it_sdh")], "ita", types=["sdh"])
    assert args[-2:] == ["-disposition:s:1", "default+hearing_impaired"]
    args = build_subtitle_disposition_args([_info("it-it_forced"), _info("en-us")], "", types=["forced"], audio_lang="ita")
    assert args[-2:] == ["-disposition:s:0", "default+forced"]
