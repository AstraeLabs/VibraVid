# 15.12.26

"""The TUI says when a download starts and how it ends: in particular that a file was already there, which the service only prints."""

import sys
from types import SimpleNamespace

import pytest
from rich.console import Console
from textual.app import App

from VibraVid.core.downloader.base import DownloadCancelled
from VibraVid.core.ui.outcome import FILE_EXISTS, NO_TRACK_MATCHED, SKIP_REASONS, DownloadOutcome, report_skipped
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.tui import bridge
from VibraVid.tui.download_runner import outcome_notices, run_download
from VibraVid.tui.i18n import set_language
from VibraVid.tui.screens import queue as queue_module
from VibraVid.tui.screens.queue import QueueScreen
from VibraVid.utils import hooks

FILE = "/media/Film [1080p].mkv"
ITEM = SimpleNamespace(name="Film")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(hooks, "execute_hooks", lambda *args, **kwargs: None)
    monkeypatch.setattr(download_tracker, "_persist_history_entry", lambda entry: None)
    monkeypatch.setattr(download_tracker, "history", [])
    monkeypatch.setattr(download_tracker, "_history_loaded", True)
    monkeypatch.setattr(download_tracker, "downloads", {})
    set_language("en")


class _FakeApp:
    """Collects the notices; ``call_from_thread`` runs at once."""

    def __init__(self):
        self.notices = []

    def call_from_thread(self, fn, *args, **kwargs):
        fn(*args, **kwargs)

    def notify(self, text, severity="information", timeout=None, markup=True):
        assert markup is False  # "[1080p]" in a file name is text, not markup
        self.notices.append((severity, text))


def _run(monkeypatch, service):
    """The notices of one download run by the fake *service* function."""
    app = _FakeApp()
    monkeypatch.setattr(bridge, "_get_api", lambda site: SimpleNamespace(start_download=lambda item, season=None, episodes=None: service()))
    run_download(app, "test", ITEM)
    return app.notices


def test_an_existing_file_is_a_warning_with_its_name(monkeypatch):
    notices = _run(monkeypatch, lambda: report_skipped(FILE_EXISTS, FILE) or True)

    assert notices == [
        ("information", "Started download for 'Film'"),
        ("warning", "File already exists, not downloaded again: Film [1080p].mkv"),
    ]


def test_the_start_is_told_before_the_service_runs(monkeypatch):
    app = _FakeApp()
    seen = []
    monkeypatch.setattr(bridge, "start_download", lambda *args, **kwargs: seen.extend(app.notices))
    run_download(app, "test", ITEM)

    assert seen == [("information", "Started download for 'Film'")]


def test_a_season_partly_downloaded_counts_both(monkeypatch):
    def service():
        for number in (1, 2):
            report_skipped(FILE_EXISTS, f"E{number}.mkv")
        for number in (3, 4, 5):
            download_tracker.start_download(f"d{number}", "Show", "test")
            download_tracker.complete_download(f"d{number}", success=True)
        return True

    assert _run(monkeypatch, service)[1:] == [
        ("information", "3 downloads completed"),
        ("warning", "2 files already exist, not downloaded again"),
    ]


def test_a_failure_is_told_and_leaves_nothing_running(monkeypatch):
    def service():
        download_tracker.start_download("d1", "Film", "test")
        raise RuntimeError("no [key] for this title")

    notices = _run(monkeypatch, service)

    assert notices[1:] == [("error", "Download error: no [key] for this title")]
    assert download_tracker.get_active_downloads() == []
    assert download_tracker.get_history()[0]["status"] == "failed"


def test_a_stop_by_the_user_is_not_an_error(monkeypatch):
    def service():
        download_tracker.start_download("d1", "Film", "test")
        raise DownloadCancelled("Download cancelled by user.")

    assert _run(monkeypatch, service)[1:] == [("information", "Download cancelled")]
    assert download_tracker.get_history()[0]["status"] == "cancelled"


def test_a_run_that_did_nothing_shows_what_the_service_printed(monkeypatch):
    bridge.install_stdio_proxy()
    try:
        notices = _run(monkeypatch, lambda: Console().print("[red]No episodes found for season 3") or True)
    finally:
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__

    assert notices[1:] == [("warning", "Nothing was downloaded: No episodes found for season 3")]


def test_some_failed_episodes_are_told_even_if_the_others_went_well():
    outcome = DownloadOutcome(finished=[{"status": "completed", "title": "Show", "season": 1, "episode": 2}], failures=["1 episode(s) failed for season 1"])

    assert [tuple(notice) for notice in outcome_notices(outcome)] == [
        ("Download completed: Show S01E02", "information"),
        ("Download error: 1 episode(s) failed for season 1", "error"),
    ]


@pytest.mark.parametrize("language", ["it", "en"])
def test_every_skip_reason_has_a_message_in_both_languages(language):
    set_language(language)
    for reason in SKIP_REASONS:
        for paths in (["a.mkv"], ["a.mkv", "b.mkv"]):
            (notice,) = outcome_notices(DownloadOutcome(skipped=[(reason, path) for path in paths]))
            assert notice.severity == "warning"
            assert ("a.mkv" if len(paths) == 1 else "2") in notice.text


@pytest.mark.anyio
async def test_the_queue_tells_files_already_there_and_failed_jobs(monkeypatch, tmp_path):
    """Real child processes: what they print is all the queue knows about them."""
    jobs = {
        "there": f"print('{FILE_EXISTS}: Film [1080p].mkv')",
        "filter": f"print('{NO_TRACK_MATCHED}: Other.mkv')",
        "broken": "import sys; print('no key for this title'); sys.exit(1)",
    }
    waiting = [{"id": name, "argv": ["-s", name.title()], "status": "pending"} for name in jobs]
    log = tmp_path / "logs" / "filter.log"
    notices = []

    log.parent.mkdir()
    log.write_text(f"{FILE_EXISTS}: from an earlier attempt.mkv\n", encoding="utf-8")
    monkeypatch.setattr(queue_module, "_queue_dir", lambda: str(tmp_path))
    monkeypatch.setattr(queue_module, "_all_queue_paths", lambda: [])
    monkeypatch.setattr(queue_module, "_claim_next_any", lambda paths, ids: (waiting.pop(0), "q") if waiting else (None, None))
    monkeypatch.setattr(queue_module, "_finish_item", lambda *args: None)
    monkeypatch.setattr(queue_module, "_child_command", lambda argv: [sys.executable, "-c", jobs[argv[1].lower()]])

    class TestApp(App):
        def on_mount(self):
            self.push_screen(QueueScreen())

        def notify(self, message, *, severity="information", **kwargs):
            notices.append((severity, message))

    app = TestApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen._on_run_queue()
        await app.workers.wait_for_complete()
        await pilot.pause()

    assert notices == [
        ("information", "Queue started"),
        ("warning", "There: File already exists, not downloaded again: Film [1080p].mkv"),
        ("warning", "Filter: No track matches the filter, skipped: Other.mkv"),
        ("error", "Broken: failed. no key for this title"),
        ("warning", "Queue finished: 2 succeeded, 1 failed"),
    ]


def test_the_web_gui_flag_is_released_after_the_run(monkeypatch):
    _run(monkeypatch, lambda: True)
    assert not getattr(context_tracker.local, "is_gui", False)
