# 19.10.26

from types import SimpleNamespace

import pytest

from VibraVid.cli.run import setup_argument_parser
from VibraVid.core.downloader import base, mp4
from VibraVid.core.downloader.util._delay import download_delay
from VibraVid.core.run_plan import RunPlan, RunPlanError
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.utils import config_manager


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(base, "download_delay", lambda: 15)
    monkeypatch.setattr(mp4, "download_delay", lambda: 15)
    monkeypatch.setattr(base.time, "sleep", calls.append)
    monkeypatch.setattr(mp4.time, "sleep", calls.append)
    monkeypatch.setattr(context_tracker, "capture_keys", None)
    return calls


def test_export_waits_after_each_hls_dash_ism_episode(sleeps, monkeypatch):
    monkeypatch.setattr(context_tracker, "export_file", "out.json")
    stub = SimpleNamespace(output_path="ep.mkv", download_id="d1")
    for _ in range(3):
        base.BaseDownloader._skip_download_result(stub)
    assert sleeps == [15, 15, 15]


def test_export_waits_after_each_mp4_episode(sleeps, monkeypatch):
    import VibraVid.core.downloader.util._export as _export
    monkeypatch.setattr(_export, "write_export", lambda media, file: file)
    monkeypatch.setattr(context_tracker, "export_file", "out.json")
    monkeypatch.setattr(context_tracker, "capture", None)
    for i in range(3):
        assert mp4.MP4_Downloader(f"https://x/{i}.mp4", f"ep{i}.mp4")[1] is False
    assert sleeps == [15, 15, 15]


def test_remote_capture_never_waits(sleeps, monkeypatch):
    monkeypatch.setattr(context_tracker, "export_file", None)
    monkeypatch.setattr(context_tracker, "capture_keys", [])
    base.BaseDownloader._skip_download_result(SimpleNamespace(output_path="ep.mkv", download_id="d1"))
    assert sleeps == []


def test_export_keys_alone_waits_too(sleeps, monkeypatch):
    monkeypatch.setattr(context_tracker, "export_file", None)
    monkeypatch.setattr(context_tracker, "export_keys", "")
    base.BaseDownloader._skip_download_result(SimpleNamespace(output_path="ep.mkv", download_id="d1"))
    assert sleeps == [15]


def _plan(*argv):
    parser, _ = setup_argument_parser({})
    return RunPlan.from_args(parser.parse_args(list(argv)))


@pytest.mark.parametrize("seconds", [60, 0])
def test_delay_flag_replaces_the_config_for_the_run_even_with_the_downloaders_already_loaded(seconds):
    plan = _plan("--delay", str(seconds))
    override = config_manager.config

    assert plan.to_argv() == ["--delay", str(seconds)]
    try:
        override.set_run_override("DOWNLOAD", "delay_after_download", 7)
        assert download_delay() == 7
        for (section, key), value in plan._config_values().items():
            override.set_run_override(section, key, value)
        assert download_delay() == seconds
    finally:
        override.clear_run_override("DOWNLOAD", "delay_after_download")


def test_a_negative_delay_is_refused():
    with pytest.raises(RunPlanError, match="--delay"):
        _plan("--delay", "-5").check()
