# 15.12.26

"""A file that is not downloaded (already there, no matching track, downloads off) must be told to whoever started the run."""

from types import SimpleNamespace

import pytest

from VibraVid.core.downloader import base, mp4
from VibraVid.core.downloader.base import DownloadResult
from VibraVid.core.ui.outcome import (
    DOWNLOADS_OFF,
    FILE_EXISTS,
    NO_TRACK_MATCHED,
    collect_outcome,
    report_skipped,
    skipped_in_output,
)
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.services._base import site_search_manager
from VibraVid.utils import hooks

URL = "https://example.test/video.mp4"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(hooks, "execute_hooks", lambda *args, **kwargs: None)
    monkeypatch.setattr(download_tracker, "_persist_history_entry", lambda entry: None)
    monkeypatch.setattr(download_tracker, "history", [])
    monkeypatch.setattr(download_tracker, "_history_loaded", True)
    monkeypatch.setattr(mp4, "SKIP_DOWNLOAD", False)
    yield
    download_tracker.downloads.clear()
    context_tracker.skip_download = False


def _open_entry(download_id="d1"):
    download_tracker.start_download(download_id, "Film", "test")
    return download_id


class _Downloader(base.BaseDownloader):
    def __init__(self, path, no_match=False):
        self.output_path = str(path)
        self.download_id = _open_entry()
        self.file_already_exists = True
        self.media_downloader = type("Media", (), {"no_match_skip": no_match})()


def test_an_existing_mp4_is_reported_and_is_not_an_error(tmp_path):
    target = tmp_path / "Film [1080p].mp4"
    target.write_bytes(b"x")
    downloader = mp4.MP4FileDownloader(URL, str(target))
    downloader.path = str(target)

    with collect_outcome() as outcome:
        assert downloader.download() == (None, False, None)

    assert outcome.skipped == [(FILE_EXISTS, str(target))]
    assert context_tracker.outcome is None


def test_a_wrong_address_is_an_error_and_not_a_silent_success(tmp_path):
    result = mp4.MP4FileDownloader("ftp://example.test/a", str(tmp_path / "a.mp4")).download()

    assert result[1] is True and "address" in result[2]


def test_an_existing_manifest_download_is_reported(tmp_path):
    downloader = _Downloader(tmp_path / "Show.mkv")

    with collect_outcome() as outcome:
        result = downloader._precheck("https://example.test/a.mpd")

    assert result.error is None
    assert outcome.skipped == [(FILE_EXISTS, str(tmp_path / "Show.mkv"))]


@pytest.mark.parametrize(("method", "reason"), [("_no_match_result", NO_TRACK_MATCHED), ("_skip_download_result", DOWNLOADS_OFF)])
def test_a_skipped_download_does_not_stay_running_for_ever(tmp_path, monkeypatch, method, reason):
    monkeypatch.setattr(base, "download_delay", lambda: 0)
    downloader = _Downloader(tmp_path / "Film.mkv", no_match=True)
    assert len(download_tracker.get_active_downloads()) == 1

    with collect_outcome() as outcome:
        getattr(downloader, method)()

    assert outcome.skipped_by_reason() == {reason: [str(tmp_path / "Film.mkv")]}
    assert download_tracker.get_active_downloads() == []
    assert download_tracker.get_history() == []


def test_the_outcome_lists_what_the_run_opened_and_closed():
    with collect_outcome() as outcome:
        download_tracker.complete_download(_open_entry("ok"), success=True, path="a.mkv")
        download_tracker.complete_download(_open_entry("ko"), success=False, error="boom")
        download_tracker.complete_download(_open_entry("stop"), success=False, error="cancelled")
    download_tracker.complete_download(_open_entry("later"), success=True)

    assert outcome.started == {"ok", "ko", "stop"}
    assert [entry["id"] for entry in outcome.with_status("completed")] == ["ok"]
    assert [entry["id"] for entry in outcome.with_status("failed")] == ["ko"]
    assert [entry["id"] for entry in outcome.with_status("cancelled")] == ["stop"]


def test_another_process_reads_the_same_thing_from_the_printed_lines(capsys):
    long_name = "A very long title that a terminal of eighty columns would break in two lines S01E01 [1080p].mkv"
    report_skipped(FILE_EXISTS, f"/media/{long_name}")
    report_skipped(DOWNLOADS_OFF, "/media/b.mkv")

    assert skipped_in_output(f"Downloading: x\n{capsys.readouterr().out}") == {FILE_EXISTS: [long_name], DOWNLOADS_OFF: ["b.mkv"]}


@pytest.mark.parametrize("kind", ["film", "song", "live"])
@pytest.mark.parametrize(("result", "expected"), [
    (DownloadResult(None, True), False),  # what some services return after printing the reason
    (False, False),
    (DownloadResult(None, True, "no key"), False),
    (DownloadResult("a.mkv", False), True),
    (DownloadResult(None, False), True),  # an mp4 that was already there
])
def test_a_failure_without_a_reason_is_still_a_failure(monkeypatch, kind, result, expected):
    monkeypatch.setattr(site_search_manager, "tmdb_artwork", SimpleNamespace(resolve_movie_poster_url=lambda **kwargs: None))
    monkeypatch.setattr(site_search_manager, "_set_sidecar_target", lambda *args: None)

    done = site_search_manager.base_process_search_result(
        SimpleNamespace(name="Film", type=kind), download_film_func=lambda item: result, download_live_func=lambda item: result,
    )

    assert done is expected
