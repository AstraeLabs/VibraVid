# ruff: noqa: E402

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUI_DIR = ROOT / "GUI"
for path in (ROOT, GUI_DIR):
    value = str(path)
    if value not in sys.path:
        sys.path.insert(0, value)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django

django.setup()

import pytest

from searchapp.views import _shared
from VibraVid.core.ui.outcome import FILE_EXISTS, report_skipped
from VibraVid.core.ui.tracker import ContextTracker, context_tracker


@pytest.fixture(autouse=True)
def _restore_context_tracker():
    """Running a GUI download flips process-wide GUI mode on; don't leak it into other tests."""
    saved_global = ContextTracker._global_is_gui
    saved_local = dict(context_tracker.local.__dict__)
    yield
    ContextTracker._global_is_gui = saved_global
    context_tracker.local.__dict__.clear()
    context_tracker.local.__dict__.update(saved_local)


class _FailedProvider:
    def start_download(self, media_item, season=None, episodes=None):
        return False


def test_provider_false_result_is_terminal_failure(monkeypatch):
    provider = _FailedProvider()

    monkeypatch.setattr(_shared, "get_api", lambda site: provider)
    monkeypatch.setattr(_shared, "_add_scheduled_download", lambda *args, **kwargs: None)
    monkeypatch.setattr(_shared, "_remove_scheduled_download", lambda *args, **kwargs: None)
    monkeypatch.setattr(_shared, "_acquire_download_slot", lambda: None)
    monkeypatch.setattr(_shared, "_release_download_slot", lambda: None)
    monkeypatch.setattr(_shared, "_is_scheduled_cancelled", lambda download_id: False)
    monkeypatch.setattr(_shared, "_log_gui_equivalent_command", lambda *args, **kwargs: None)

    class _ImmediateFuture:
        def __init__(self, fn):
            try:
                self._result = fn()
                self._error = None
            except Exception as exc:
                self._result = None
                self._error = exc

        def result(self):
            if self._error:
                raise self._error
            return self._result

    monkeypatch.setattr(_shared, "_submit_download_task", lambda fn: _ImmediateFuture(fn))

    failures = []
    monkeypatch.setattr(
        _shared,
        "_mark_task_failed",
        lambda download_id, title, site, media_type, error: failures.append(
            {
                "download_id": download_id,
                "title": title,
                "site": site,
                "media_type": media_type,
                "error": error,
            }
        ),
    )

    future = _shared._run_download_in_thread(
        "streamingcommunity",
        {
            "name": "Cime tempestose",
            "type": "film",
            "slug": "",
        },
    )

    try:
        future.result()
    except RuntimeError as exc:
        assert str(exc) == "streamingcommunity reported that the download did not complete successfully"
    else:
        raise AssertionError("provider False result must fail the GUI download task")

    assert len(failures) == 1
    assert failures[0]["site"] == "streamingcommunity"
    assert failures[0]["title"] == "Cime tempestose"
    assert failures[0]["error"] == "streamingcommunity reported that the download did not complete successfully"


def _run_existing(monkeypatch, files, **options):
    """Run a GUI job whose provider finds *files* already there; returns (result, history entries written)."""
    entries = []

    class _Provider:
        supports_quality_discovery = False
        supports_audio_selection = False

        def start_download(self, media_item, season=None, episodes=None):
            for path in files:
                report_skipped(FILE_EXISTS, path)
            return True

    monkeypatch.setattr(_shared, "get_api", lambda site: _Provider())
    monkeypatch.setattr(_shared, "_log_gui_equivalent_command", lambda *args, **kwargs: None)
    monkeypatch.setattr(_shared.download_tracker, "history", [])
    monkeypatch.setattr(_shared.download_tracker, "_history_loaded", True)
    monkeypatch.setattr(_shared.download_tracker, "_persist_history_entry", entries.append)
    task = _shared._run_download_in_thread("test", {"name": "Show", "type": "tv"}, season="1", episodes="1-3", media_type="Serie", _submit=False, _metadata=[], **options)
    return task(), entries


def test_files_already_there_leave_one_entry_instead_of_nothing(monkeypatch):
    result, entries = _run_existing(monkeypatch, ["a.mkv", "b.mkv", "c.mkv"])

    assert result is False  # nothing was downloaded: Watchlist and Sonarr must not take it for a download
    assert [(entry["status"], entry["error"], entry["path"]) for entry in entries] == [("skipped", "3 files already exist", None)]
    assert entries[0]["title"] == "Show - S1 E1-3"


def test_one_file_already_there_keeps_its_path(monkeypatch):
    _, entries = _run_existing(monkeypatch, ["/media/a.mkv"])

    assert [(entry["error"], entry["path"]) for entry in entries] == [(FILE_EXISTS, "/media/a.mkv")]


def test_automatic_checks_do_not_fill_the_history(monkeypatch):
    _, entries = _run_existing(monkeypatch, ["a.mkv"], tell_skipped=False)

    assert entries == []


def test_a_service_that_found_nothing_is_told_to_the_user(monkeypatch):
    failures = []
    monkeypatch.setattr(_shared, "_mark_task_failed", lambda *args: failures.append(args))

    assert _run_existing(monkeypatch, [])[0] is False
    assert [args[-1] for args in failures] == [_shared.NOTHING_DOWNLOADED]

    failures.clear()
    _run_existing(monkeypatch, [], tell_skipped=False)
    _run_existing(monkeypatch, ["a.mkv"])
    assert failures == []
