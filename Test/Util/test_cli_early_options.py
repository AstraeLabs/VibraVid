# 15.12.26

"""With ``-i SITE`` the service is loaded before argparse runs, and it reads some settings at import: the flags must already be in place."""

import sys

import pytest

from VibraVid.cli import run
from VibraVid.utils import config_manager

config = config_manager.config


@pytest.fixture(autouse=True)
def _no_leftovers():
    before = config.run_overrides()
    yield
    for section, key in set(config.run_overrides()) - set(before):
        config.clear_run_override(section, key)


@pytest.mark.parametrize(
    "argv, section, key, expected",
    [
        (["--extension", ".MP4"], "PROCESS", "extension", "mp4"),
        (["-sa", "ita,eng"], "DOWNLOAD", "select_audio", "ita|eng"),
        (["-ss", "false"], "DOWNLOAD", "select_subtitle", "false"),
        (["--delay", "60"], "DOWNLOAD", "delay_after_download", 60),
        (["--no-sidecars"], "DOWNLOAD", "write_sidecars", False),
    ],
)
def test_the_option_is_in_place_before_the_service(argv, section, key, expected):
    run._apply_config_options_early(["-i", "raiplay", "-s", "x", *argv])
    assert config.get(section, key) == expected


def test_options_of_the_service_do_not_get_in_the_way():
    run._apply_config_options_early(["-i", "raiplay", "--only-this-service", "x", "--ext", "avi", "--extension", "mp4"])
    assert config.run_overrides()[("PROCESS", "extension")] == "mp4"


@pytest.mark.parametrize("argv", [["--extension", "m/kv"], ["--extension"], ["--delay", "soon"], ["--delay", "-5"]])
def test_a_wrong_value_is_left_to_the_real_parser(argv):
    run._apply_config_options_early(["-i", "raiplay", *argv])
    assert config.run_overrides() == {}


def test_no_option_changes_nothing():
    run._apply_config_options_early(["-i", "raiplay", "-s", "x"])
    assert config.run_overrides() == {}


def test_a_vpn_node_is_not_looked_up_twice(monkeypatch):
    monkeypatch.setattr("VibraVid.vpn.spec_problem", lambda spec: pytest.fail("left to the real parser"))
    run._apply_config_options_early(["-i", "raiplay", "--vpn", "IT", "--extension", "mp4"])
    assert config.run_overrides() == {("PROCESS", "extension"): "mp4"}


def test_main_applies_them_before_loading_the_service(monkeypatch):
    seen = []

    def resolve(site, search_functions):
        seen.append((site, config.get("PROCESS", "extension")))
        raise SystemExit(0)

    monkeypatch.setattr(sys, "argv", ["manual.py", "-i", "raiplay", "-s", "x", "--extension", "mp4"])
    monkeypatch.setattr(run, "_resolve_site_module", resolve)
    monkeypatch.setattr(run, "execute_hooks", lambda *a, **k: None)

    with pytest.raises(SystemExit):
        run.main()
    assert seen == [("raiplay", "mp4")]
