# 29.11.26
# ruff: noqa: E402

import sys
from pathlib import Path
from types import SimpleNamespace

workspace_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(workspace_root))

import pytest

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from VibraVid.core.utils.quality import (
    DEFAULT_MAX_QUALITY,
    max_selectable_quality,
    normalize_quality,
    selectable_qualities,
)
from VibraVid.core.utils.resolution import parse_height, stream_height
from VibraVid.core.utils.selector import FilterSpec, video_filter_height
from VibraVid.utils import config_manager


@pytest.fixture
def max_quality():
    """Set [DOWNLOAD] max_quality via a run override (bypasses the config cache)."""
    def _set(value):
        config_manager.config.set_run_override("DOWNLOAD", "max_quality", value)
    yield _set
    config_manager.config.clear_run_override("DOWNLOAD", "max_quality")


def test_shipped_config_keeps_1080():
    shipped = tomllib.loads((workspace_root / "Conf" / "config.toml").read_text(encoding="utf-8"))
    assert shipped["DOWNLOAD"]["max_quality"] == DEFAULT_MAX_QUALITY == 1080


def test_defaults_to_1080_when_unset(monkeypatch):
    # A config without the key (whatever the local config.toml says): the default governs.
    real_get = config_manager.config.get

    def get(section, key, *args, **kwargs):
        if (section, key) == ("DOWNLOAD", "max_quality"):
            return kwargs.get("default")
        return real_get(section, key, *args, **kwargs)

    monkeypatch.setattr(config_manager.config, "get", get)
    assert max_selectable_quality() == 1080
    assert normalize_quality("1080p") == "1080p"
    with pytest.raises(ValueError):
        normalize_quality("2160p")


def test_allows_2k_and_4k_when_raised(max_quality):
    max_quality(2160)
    assert max_selectable_quality() == 2160
    assert normalize_quality("1440p") == "1440p"  # 2K
    assert normalize_quality("2160p") == "2160p"  # 4K
    with pytest.raises(ValueError):
        normalize_quality("2880p")  # above the configured ceiling


def test_accepts_int_string_and_p_suffix(max_quality):
    for raw in (2160, "2160", "2160p", " 2160P "):
        max_quality(raw)
        assert max_selectable_quality() == 2160
        assert normalize_quality("2160p") == "2160p"


def test_bad_value_falls_back_to_default(max_quality):
    max_quality("garbage")
    assert max_selectable_quality() == DEFAULT_MAX_QUALITY


def test_clamped_to_top_known_tier(max_quality):
    max_quality(99999)
    assert max_selectable_quality() == 4320
    with pytest.raises(ValueError):
        normalize_quality("9000p")  # no classifier tier, still rejected


def test_sub_1080_ceiling_rejects_1080(max_quality):
    max_quality(720)
    assert max_selectable_quality() == 720
    assert normalize_quality("720p") == "720p"
    with pytest.raises(ValueError):
        normalize_quality("1080p")


def test_empty_and_config_sentinels_always_pass(max_quality):
    max_quality(480)
    assert normalize_quality("") == ""
    assert normalize_quality("config") == ""
    assert normalize_quality(None) == ""


@pytest.mark.parametrize("ceiling, expected", [
    (1080, ["1080p", "720p", "480p"]),
    (1440, ["1440p", "1080p", "720p", "480p"]),
    (2160, ["2160p", "1440p", "1080p", "720p", "480p"]),
    (720, ["720p", "480p"]),
    (99999, ["4320p", "2880p", "2160p", "1440p", "1080p", "720p", "480p"]),
])
def test_selectable_qualities_follow_the_ceiling(max_quality, ceiling, expected):
    max_quality(ceiling)
    assert selectable_qualities() == expected
    for quality in expected:
        assert normalize_quality(quality) == quality


@pytest.mark.parametrize("raw, height", [
    ("1080", 1080), ("1080P", 1080), (" 720p ", 720), (2160, 2160), ("4k", 2160), ("UHD", 2160), ("2K", 1440),
    ("best", None), ("1080i", None), ("ita", None), ("", None), (None, None),
])
def test_one_parser_reads_every_quality(raw, height):
    assert parse_height(raw) == height


@pytest.mark.parametrize("raw, res", [("4k", "2160"), ("4K|best", "2160"), ("2k,H265", "1440"), ("1080p", "1080"), ("best", None)])
def test_select_video_accepts_the_same_names(raw, res):
    assert FilterSpec.parse(raw, "video").res == res


@pytest.mark.parametrize("height, resolution, expected", [
    (718, "1280x720", 718), (0, "1920x1080", 1080), (None, "720P", 720), (0, "n/a", 0), (0, None, 0),
])
def test_stream_height_falls_back_to_the_resolution(height, resolution, expected):
    assert stream_height(SimpleNamespace(height=height, resolution=resolution)) == expected

@pytest.mark.parametrize("spec, height", [
    ("4k", 2160), ("4k,HEVC", 2160), ("2160|best", 2160), ("r=2160:f=best", 2160), ("1080p", 1080), ("1080,H264", 1080),
    ("best", 0), ("worst", 0), ("H265", 0), ("false", 0), ("", 0),
])
def test_video_filter_height(spec, height):
    assert video_filter_height(spec) == height


def test_video_filter_height_reads_the_run_filter():
    config_manager.config.set_run_override("DOWNLOAD", "select_video", "4k")
    try:
        assert video_filter_height() == 2160
    finally:
        config_manager.config.clear_run_override("DOWNLOAD", "select_video")
