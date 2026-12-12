# 29.11.26

"""RunPlan: a run's download options are checked once, applied the same way by CLI / GUI / TUI, and never saved."""

import threading

import pytest

from VibraVid.cli.command.equivalent_command import equivalent_command_builder
from VibraVid.cli.run import setup_argument_parser
from VibraVid.core.run_plan import OPTIONS, RunPlan, RunPlanError, flag_for
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.utils import config_manager


@pytest.fixture
def parse():
    parser, _ = setup_argument_parser({})
    return lambda *argv: parser.parse_args(list(argv))


@pytest.fixture
def clean_overrides():
    before = config_manager.config.run_overrides()
    yield
    for section, key in list(config_manager.config.run_overrides()):
        if (section, key) not in before:
            config_manager.config.clear_run_override(section, key)


def test_every_cli_option_of_the_table_is_a_real_parser_flag(parse):
    parser, _ = setup_argument_parser({})
    flags = {s for action in parser._actions for s in action.option_strings}
    dests = {action.dest for action in parser._actions}
    for option in OPTIONS:
        if option.flag:
            assert option.flag in flags, option.flag
            assert option.dest in dests, option.dest
        for flag in (option.off_flag, *option.values_flags.values()):
            if flag:
                assert flag in flags, flag


def test_flags_not_given_stay_out(parse):
    assert RunPlan.from_args(parse()).values == {}


def test_values_are_normalized(parse):
    plan = RunPlan.from_args(parse("-sa", "it,en", "--extension", ".MP4", "--close-console", "false"))
    assert plan.values == {"audio": "it|en", "extension": "mp4", "close_console": False}


def test_every_problem_is_reported_at_once(parse):
    plan = RunPlan.from_args(parse("-sv", "r=abc", "-sa", "l=ita:zz=1", "--max-speed", "-3", "--metadata-provider", "tmdb,foo"))
    with pytest.raises(RunPlanError) as info:
        plan.check()
    text = str(info.value)
    assert len(info.value.errors) == 4
    assert "-sv" in text and "r=abc" in text
    assert "unknown key 'zz'" in text
    assert "--max-speed" in text
    assert "foo" in text


@pytest.mark.parametrize("spec", ["best", "1080", "1080|best,H265", "r=1080:c=hvc1:f=best", "b=-8000:f=best", "i=video_1"])
def test_valid_video_filters_pass(parse, spec):
    RunPlan.from_args(parse("-sv", spec)).check()


def test_a_height_with_p_is_refused_in_the_native_form(parse):
    with pytest.raises(RunPlanError, match="r=1080p"):
        RunPlan.from_args(parse("-sv", "r=1080p")).check()


def test_unknown_mapping_keys_are_errors():
    with pytest.raises(RunPlanError, match="not a download option"):
        RunPlan.from_mapping({"no_such_option": 1}).check()


def test_cli_apply_overrides_config_for_the_run_and_never_saves(parse, clean_overrides, monkeypatch):
    saved = []
    monkeypatch.setattr(config_manager, "save_config", lambda: saved.append(True))
    before = config_manager.config.get("PROCESS", "extension")
    stored = config_manager.config._config_dict["PROCESS"]["extension"]

    RunPlan.from_args(parse("--extension", "mp4", "-sv", "720")).check().apply_for_process()

    assert config_manager.config.get("PROCESS", "extension") == "mp4"
    assert config_manager.config.get("DOWNLOAD", "select_video") == "720"
    assert config_manager.config._config_dict["PROCESS"]["extension"] == stored  # the stored config is untouched
    assert saved == []

    config_manager.config.clear_run_override("PROCESS", "extension")
    assert config_manager.config.get("PROCESS", "extension") == before


def test_cli_apply_writes_context_defaults_for_flags_not_given(parse, clean_overrides):
    context_tracker.skip_decrypt = True
    RunPlan.from_args(parse("--no-concurrent")).apply_for_process()
    assert context_tracker.no_concurrent is True
    assert context_tracker.skip_decrypt is False  # reset like the CLI always did
    context_tracker.no_concurrent = False


def test_thread_apply_restores_and_stays_in_its_thread():
    seen = {}

    def other_thread():
        seen["other"] = context_tracker.audio_filter

    context_tracker.audio_filter = None
    plan = RunPlan.from_mapping({"audio_filter": "ita", "manual_tracks": True})
    with plan.check().apply():
        assert context_tracker.audio_filter == "ita" and context_tracker.manual_tracks is True
        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join()
    assert seen["other"] is None
    assert context_tracker.audio_filter is None and context_tracker.manual_tracks is False


def test_thread_apply_refuses_options_every_thread_would_see():
    with pytest.raises(RunPlanError, match="whole process"):
        with RunPlan.from_mapping({"extension": "mp4"}).apply():
            pass


def test_to_argv_round_trips(parse):
    argv = [
        "-sv", "1080", "-sa", "ita|eng", "--extension", "mp4", "--use_proxy", "--no-vault-cache",
        "--sidecars", "--plain-progress", "--close-console", "true", "--export", "--cdm", "mine.wvd",
    ]
    plan = RunPlan.from_args(parse(*argv))
    again = RunPlan.from_args(parse(*plan.to_argv()))
    assert again.values == plan.values
    assert RunPlan.from_args(parse("--no-sidecars")).to_argv() == ["--no-sidecars"]


def test_gui_only_options_have_no_flag():
    assert RunPlan.from_mapping({"audio_filter": "ita", "video_quality": "720"}).to_argv() == []


def test_equivalent_command_uses_the_real_flag_names():
    assert flag_for("use_proxy") == "--use_proxy"
    argv = equivalent_command_builder.build_argv_from_params(
        site="s", options={"use_proxy": True, "bypass_vault_cache": True, "max_speed_mbps": 2.5, "item_title": "X"}
    )
    assert "--use_proxy" in argv and "--no-vault-cache" in argv and "--max-speed" in argv and "--item-title" in argv
    assert "--bypass-vault-cache" not in argv and "--max-speed-mbps" not in argv


def test_format_command_quotes_what_the_shell_would_split():
    assert equivalent_command_builder.format_command(["-i", "sc", "-s", "a title"]) == 'python manual.py -i sc -s "a title"'


@pytest.mark.parametrize("spec", ["forced", "sdh", "cc", "normal", "ita_normal", "forced|ita_sdh", "forced,sdh", "1ita_normal|2forced"])
def test_subtitle_flag_words_pass(parse, spec):
    RunPlan.from_args(parse("-ss", spec)).check()


@pytest.mark.parametrize("spec", ["ita_normal_sdh", "normal_forced", "eng|1ita_normal_cc", "l=ita_normal_forced"])
def test_normal_with_another_flag_is_refused(parse, spec):
    with pytest.raises(RunPlanError, match="normal is a subtitle without flags"):
        RunPlan.from_args(parse("-ss", spec)).check()


@pytest.mark.parametrize("spec", ["ad", "normal", "ita_normal", "ita_ad", "ita;ad", "1deu_ad|2ad"])
def test_audio_words_pass(parse, spec):
    RunPlan.from_args(parse("-sa", spec)).check()


@pytest.mark.parametrize("spec", ["ita_normal_ad", "normal_ad", "eng|ita_ad_normal"])
def test_normal_audio_with_ad_is_refused(parse, spec):
    with pytest.raises(RunPlanError, match="normal is the main audio"):
        RunPlan.from_args(parse("-sa", spec)).check()
