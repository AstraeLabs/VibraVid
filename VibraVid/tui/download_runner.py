# 15.12.26

"""Run one download for a TUI screen and tell the user how it went: the service only prints it, and the TUI has no terminal to print on."""

import logging
import os
from typing import NamedTuple

from textual.app import App

from VibraVid.core.downloader.base import DownloadCancelled
from VibraVid.core.ui.outcome import DOWNLOADS_OFF, FILE_EXISTS, NO_TRACK_MATCHED, DownloadOutcome, collect_outcome
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.tui import bridge
from VibraVid.tui.i18n import t

logger = logging.getLogger(__name__)

CANCELLED = "cancelled"  # the error text the tracker files as a stop by the user, not as a failure
RESULT_SECONDS = 10  # these arrive minutes after the click: longer than Textual's 5 s
SKIP_MESSAGES = {
    FILE_EXISTS: ("outcome_exists_one", "outcome_exists_many"),
    NO_TRACK_MATCHED: ("outcome_no_track_one", "outcome_no_track_many"),
    DOWNLOADS_OFF: ("outcome_off_one", "outcome_off_many"),
}


class Notice(NamedTuple):
    text: str
    severity: str


def skip_notice(reason: str, paths: list[str]) -> Notice:
    """The warning for the files left out for one *reason* (one of ``core.ui.outcome``)."""
    one, many = SKIP_MESSAGES[reason]
    text = t(one, name=os.path.basename(paths[0])) if len(paths) == 1 else t(many, count=len(paths))
    return Notice(text, "warning")


def _entry_name(entry: dict) -> str:
    title = str(entry.get("title") or "?")
    season, episode = entry.get("season"), entry.get("episode")
    return f"{title} S{int(season):02d}E{int(episode):02d}" if season and episode else title


def outcome_notices(outcome: DownloadOutcome, error: Exception | None = None) -> list[Notice]:
    """What to tell the user about a finished run, one notice per kind of result; never an empty list."""
    notices: list[Notice] = []
    completed = outcome.with_status("completed")
    failed = outcome.with_status("failed")

    if len(completed) == 1:
        notices.append(Notice(t("outcome_completed_one", name=_entry_name(completed[0])), "information"))
    elif completed:
        notices.append(Notice(t("outcome_completed_many", count=len(completed)), "information"))

    notices.extend(skip_notice(reason, paths) for reason, paths in outcome.skipped_by_reason().items())

    if isinstance(error, DownloadCancelled) or (error is None and outcome.with_status("cancelled")):
        notices.append(Notice(t("outcome_cancelled"), "information"))
    elif error is not None:
        notices.append(Notice(t("download_error", error=str(error) or type(error).__name__), "error"))
    elif outcome.failures:
        notices.extend(Notice(t("download_error", error=failure), "error") for failure in outcome.failures)
    else:
        notices.extend(Notice(t("download_error", error=f"{_entry_name(entry)}: {entry.get('error') or '?'}"), "error") for entry in failed)

    return notices or [Notice(t("outcome_nothing", reason=outcome.printed or "-"), "warning")]


def _close_open_entries(outcome: DownloadOutcome, error: Exception | None) -> None:
    """An entry the downloader left open would stay "running" on the Downloads screen until the app is closed."""
    reason = CANCELLED if isinstance(error, DownloadCancelled) else str(error)

    for download_id in outcome.started:
        if error is not None:
            download_tracker.complete_download(download_id, success=False, error=reason)
        download_tracker.discard(download_id)


def run_download(app: App, site: str, item: object, season: str | None = None, episodes: str | None = None) -> None:
    """Download *item* on the calling worker thread; everything the user must know ends up in a notice."""
    name = str(getattr(item, "name", "") or site)
    error: Exception | None = None

    def tell(notice: Notice, seconds: float | None = None) -> None:
        try:
            app.call_from_thread(app.notify, notice.text, severity=notice.severity, timeout=seconds, markup=False)
        except Exception:
            logger.debug(f"Notice not shown, the app is closing: {notice.text}", exc_info=True)

    context_tracker.is_gui = True
    tell(Notice(t("started_download_for", item=name), "information"))
    try:
        with collect_outcome() as outcome:
            try:
                bridge.start_download(site, item, season=season, episodes=episodes)
            except Exception as exc:
                logger.exception(f"Download of {name} from {site} failed")
                error = exc
            _close_open_entries(outcome, error)
        for notice in outcome_notices(outcome, error):
            tell(notice, RESULT_SECONDS)
    finally:
        context_tracker.is_gui = False
