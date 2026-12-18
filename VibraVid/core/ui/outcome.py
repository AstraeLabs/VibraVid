# 15.12.26

"""What became of the files a run was asked for: the terminal prints it, the TUI and the web GUI read it from here."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from rich.console import Console
from rich.markup import escape

from VibraVid.core.ui.tracker import context_tracker

FILE_EXISTS = "File already exists"
NO_TRACK_MATCHED = "No track matches the requested filter"
DOWNLOADS_OFF = "Downloads are switched off (skip_download)"

SKIP_REASONS = (FILE_EXISTS, NO_TRACK_MATCHED, DOWNLOADS_OFF)

console = Console()


@dataclass
class DownloadOutcome:
    """Filled in by the downloaders while :func:`collect_outcome` is open on their thread."""

    started: set[str] = field(default_factory=set)  # tracker ids opened by this run
    finished: list[dict] = field(default_factory=list)  # tracker entries closed by this run: completed, failed or cancelled
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (reason, path) of what was deliberately not downloaded
    failures: list[str] = field(default_factory=list)  # seasons where only some episodes failed: no exception reaches the caller
    printed: str = ""  # the last lines the service printed

    def with_status(self, status: str) -> list[dict]:
        return [entry for entry in self.finished if entry.get("status") == status]

    def skipped_by_reason(self) -> dict[str, list[str]]:
        reasons: dict[str, list[str]] = {}
        for reason, path in self.skipped:
            reasons.setdefault(reason, []).append(path)
        return reasons


@contextmanager
def collect_outcome() -> Iterator[DownloadOutcome]:
    """Collect the outcome of every download started by this thread inside the block."""
    previous = context_tracker.outcome
    outcome = DownloadOutcome()

    context_tracker.outcome = outcome
    try:
        yield outcome
    finally:
        context_tracker.outcome = previous


def report_skipped(reason: str, path: object) -> None:
    """A file is deliberately not downloaded: say it on the terminal and to whoever is collecting the outcome."""
    outcome = context_tracker.outcome

    console.print(f"[yellow]{reason}: {escape(os.path.basename(str(path)))}", soft_wrap=True)
    if outcome is not None:
        outcome.skipped.append((reason, str(path)))


def skipped_in_output(text: str) -> dict[str, list[str]]:
    """``{reason: [file name]}`` read back from what another VibraVid process printed through :func:`report_skipped`."""
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        reason, separator, name = line.strip().partition(": ")
        if separator and reason in SKIP_REASONS:
            found.setdefault(reason, []).append(name)
    return found
