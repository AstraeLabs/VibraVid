# 29.11.26
# ruff: noqa: E402

import sys
from pathlib import Path

workspace_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(workspace_root))

import pytest

from VibraVid.core.utils.quality import (
    DEFAULT_MAX_QUALITY,
    max_selectable_quality,
    normalize_quality,
)
from VibraVid.utils import config_manager


@pytest.fixture
def max_quality():
    """Set [DOWNLOAD] max_quality via a run override (bypasses the config cache)."""
    def _set(value):
        config_manager.config.set_run_override("DOWNLOAD", "max_quality", value)
    yield _set
    config_manager.config.clear_run_override("DOWNLOAD", "max_quality")


def test_defaults_to_1080_when_unset():
    # No override set: the shipped default governs.
    assert max_selectable_quality() == DEFAULT_MAX_QUALITY == 1080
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
