# 30.07.26
# by @ManoloZocco

"""Queue screen: batch queue viewer, runner and queue item manager."""

import logging
import os
import shlex
import subprocess
import sys
import threading

from rich.markup import escape
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widgets import Button, DataTable, Input, Static

from VibraVid.cli.command.equivalent_command import equivalent_command_builder
from VibraVid.cli.command.queue import (
    _all_queue_paths,
    _child_command,
    _claim_next_any,
    _finish_item,
    _load_queue,
    _queue_dir,
    _QueueLock,
    _save_queue,
    clear,
    enqueue_argv,
    queue_item_label,
    remove,
)
from VibraVid.core.ui.outcome import skipped_in_output
from VibraVid.tui.download_runner import RESULT_SECONDS, skip_notice
from VibraVid.tui.i18n import t
from VibraVid.tui.widgets.custom_footer import CustomFooter
from VibraVid.tui.widgets.topbar import TopBar

logger = logging.getLogger(__name__)


class EnqueueModal(ModalScreen[str | None]):
    """Modal dialog to enqueue a custom command or flag set."""

    def compose(self) -> ComposeResult:
        with Vertical(id="enqueue-modal-box"):
            yield Static(t("enqueue_job"), classes="panel-title")
            yield Static(
                t("enter_cli_args_hint"),
                classes="placeholder-hint",
            )
            yield Input(
                placeholder=t("enqueue_input_placeholder"),
                id="enqueue-input",
            )
            with Horizontal(id="modal-buttons"):
                yield Button(t("enqueue_job"), id="submit-btn", variant="primary")
                yield Button(t("cancel"), id="cancel-btn")

    @on(Button.Pressed, "#submit-btn")
    def _on_submit(self) -> None:
        val = self.query_one("#enqueue-input", Input).value.strip()
        self.dismiss(val if val else None)

    @on(Input.Submitted, "#enqueue-input")
    def _on_input_submitted(self, event: Input.Submitted) -> None:
        val = event.value.strip()
        self.dismiss(val if val else None)

    @on(Button.Pressed, "#cancel-btn")
    def _on_cancel(self) -> None:
        self.dismiss(None)


class QueueScreen(Screen):
    """Batch queue management screen."""

    def __init__(self) -> None:
        super().__init__()
        self._refresh_timer: Timer | None = None
        self._loaded_items: list[tuple[dict, str]] = []  # (item_dict, queue_file_path)
        self._is_worker_running: bool = False
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._last_signature: tuple | None = None

    def compose(self) -> ComposeResult:
        yield TopBar(t("nav_queue"), t("ctx_queue"))
        with Vertical(id="queue-panel"):
            yield Static(t("batch_queue"), classes="panel-title")
            yield Static(t("loading"), id="queue-status-text", classes="detail-meta")
            yield DataTable(id="queue-table")
            yield Static(t("item_detail"), classes="panel-title")
            yield Static(
                t("select_queue_item_view_details"),
                id="queue-item-detail",
                classes="queue-detail-box",
            )
            with Horizontal(id="queue-actions"):
                yield Button(t("run_queue"), id="run-queue-btn", variant="primary")
                yield Button(t("enqueue_job"), id="add-command-btn")
                yield Button(t("remove_item"), id="remove-btn")
                yield Button(t("retry_failed"), id="retry-btn")
                yield Button(t("clear_queue"), id="clear-queue-btn")
                yield Button(t("clear_completed"), id="queue-btn-clear")
        yield CustomFooter([("↑↓", t("hint_move")), ("tab", t("hint_field"))])

    def on_mount(self) -> None:
        table = self.query_one("#queue-table", DataTable)
        table.add_columns(
            t("col_id"),
            t("col_queue_tag"),
            t("col_status"),
            t("col_cmd_args"),
            t("col_enqueued"),
            t("col_attempts"),
        )
        table.cursor_type = "row"
        table.show_cursor = True

        self._refresh_timer = self.set_interval(1.0, self._refresh_queue)
        self._refresh_queue()

    def on_unmount(self) -> None:
        if self._refresh_timer:
            self._refresh_timer.stop()
        if self._is_worker_running:
            self._stop.set()
            self._kill_child()

    @staticmethod
    def _log_path(item_id: str, create: bool = False) -> str:
        """Per-item log of the child process (its output cannot go to the terminal the TUI is drawing on)."""
        log_dir = os.path.join(_queue_dir(), "logs")
        if create:
            os.makedirs(log_dir, exist_ok=True)
        return os.path.join(log_dir, f"{item_id}.log")

    def _log_since(self, item_id: str, start: int) -> str:
        """What the last run of an item wrote: its log keeps the previous attempts too."""
        try:
            with open(self._log_path(item_id), "rb") as fh:
                fh.seek(start)
                return fh.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _tell_result(self, item: dict, failed: bool, output: str) -> None:
        """Notices for one finished job: a job whose files were already there ends like a successful one."""
        title = queue_item_label(item)[:60]

        if failed:
            reason = " ".join(self._log_tail(item["id"], lines=1))
            self._notify(t("queue_item_failed", title=title, reason=reason), "error")
            return
        for reason, names in skipped_in_output(output).items():
            self._notify(t("queue_item_skipped", title=title, reason=skip_notice(reason, names).text), "warning")

    def _notify(self, text: str, severity: str) -> None:
        """A notice from the worker thread; markup off because titles and file names can hold square brackets."""
        self._ui(self.app.notify, text, severity=severity, timeout=RESULT_SECONDS, markup=False)

    def _log_tail(self, item_id: str, lines: int = 3) -> list[str]:
        try:
            with open(self._log_path(item_id), "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - 4096))
                text = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return []
        return [ln.strip()[:150] for ln in text.splitlines() if ln.strip()][-lines:]

    def _refresh_queue(self) -> None:
        """Reload all queued items from .cache/queue and update table & details."""
        paths = _all_queue_paths()
        loaded: list[tuple[dict, str]] = []
        counts: dict[str, int] = {"pending": 0, "running": 0, "done": 0, "failed": 0, "interrupted": 0}

        for path in paths:
            data = _load_queue(path)
            items = data.get("items", [])
            for it in items:
                loaded.append((it, path))
                st = it.get("status", "unknown")
                counts[st] = counts.get(st, 0) + 1

        signature = (
            self._is_worker_running,
            tuple((it.get("id"), it.get("status"), it.get("attempts"), path) for it, path in loaded),
        )
        if signature == self._last_signature:
            self._update_item_detail()  # the log tail of a running item keeps moving
            return
        self._last_signature = signature

        self._loaded_items = loaded
        table = self.query_one("#queue-table", DataTable)
        current_cursor = table.cursor_row

        table.clear()

        for item, path in self._loaded_items:
            item_id = item.get("id", "?")
            tag = item.get("tag") or os.path.splitext(os.path.basename(path))[0]
            status = item.get("status", "pending")
            argv_str = queue_item_label(item)
            enqueued = item.get("enqueued_at", "-")
            attempts = str(item.get("attempts", 0))

            # Style status column text
            if status == "done":
                status_formatted = f"[green]{status}[/green]"
            elif status == "failed":
                status_formatted = f"[red]{status}[/red]"
            elif status == "running":
                status_formatted = f"[cyan]{status}[/cyan]"
            elif status == "interrupted":
                status_formatted = f"[magenta]{status}[/magenta]"
            else:
                status_formatted = f"[yellow]{status}[/yellow]"

            table.add_row(
                item_id,
                tag,
                status_formatted,
                argv_str[:70] + ("..." if len(argv_str) > 70 else ""),
                enqueued,
                attempts,
                key=item_id,
            )

        if current_cursor is not None and current_cursor < len(self._loaded_items):
            table.move_cursor(row=current_cursor)

        status_msg = (
            f"Total: {len(loaded)} items  ·  "
            f"[yellow]Pending: {counts.get('pending', 0)}[/yellow]  ·  "
            f"[cyan]Running: {counts.get('running', 0)}[/cyan]  ·  "
            f"[green]Done: {counts.get('done', 0)}[/green]  ·  "
            f"[red]Failed: {counts.get('failed', 0)}[/red]  ·  "
            f"[magenta]Interrupted: {counts.get('interrupted', 0)}[/magenta]"
        )
        self.query_one("#queue-status-text", Static).update(status_msg)

        self._update_item_detail()
        self._update_buttons(counts)

    def _update_item_detail(self) -> None:
        table = self.query_one("#queue-table", DataTable)
        detail_box = self.query_one("#queue-item-detail", Static)

        if table.cursor_row is None or not self._loaded_items or table.cursor_row >= len(self._loaded_items):
            detail_box.update(t("select_queue_item_view_details"))
            return

        item, path = self._loaded_items[table.cursor_row]
        lines = [
            f"[bold cyan]Item ID:[/] {item.get('id', '?')}   [bold cyan]Queue File:[/] {os.path.basename(path)}",
            f"[bold cyan]Status:[/] {item.get('status', '?')}   [bold cyan]Attempts:[/] {item.get('attempts', 0)}",
            f"[bold cyan]Command:[/] {escape(equivalent_command_builder.format_command(item.get('argv', [])))}",
            f"[bold cyan]Enqueued:[/] {item.get('enqueued_at', '-')}   [bold cyan]Started:[/] {item.get('started_at', '-')}   [bold cyan]Finished:[/] {item.get('finished_at', '-')}",
        ]
        if item.get("returncode") is not None:
            lines.append(f"[bold cyan]Return Code:[/] {item.get('returncode')}")
        
        tail = self._log_tail(item.get("id", ""))
        if tail:
            lines.append("[bold cyan]Log:[/] " + escape(tail[-1]))

        detail_box.update("\n".join(lines))

    def _update_buttons(self, counts: dict[str, int]) -> None:
        run_btn = self.query_one("#run-queue-btn", Button)
        remove_btn = self.query_one("#remove-btn", Button)
        retry_btn = self.query_one("#retry-btn", Button)
        clear_btn = self.query_one("#clear-queue-btn", Button)

        has_runnable = (counts.get("pending", 0) + counts.get("interrupted", 0)) > 0
        run_btn.disabled = self._is_worker_running or not has_runnable
        clear_btn.disabled = self._is_worker_running or len(self._loaded_items) == 0

        table = self.query_one("#queue-table", DataTable)
        if table.cursor_row is not None and table.cursor_row < len(self._loaded_items):
            item, _ = self._loaded_items[table.cursor_row]
            st = item.get("status")
            remove_btn.disabled = st == "running" or self._is_worker_running
            retry_btn.disabled = st not in ("failed", "interrupted")
        else:
            remove_btn.disabled = True
            retry_btn.disabled = True

    @on(DataTable.RowSelected, "#queue-table")
    @on(DataTable.RowHighlighted, "#queue-table")
    def _on_row_changed(self) -> None:
        self._update_item_detail()
        counts = {}
        for item, _ in self._loaded_items:
            st = item.get("status", "?")
            counts[st] = counts.get(st, 0) + 1
        self._update_buttons(counts)

    # ── Actions ───────────────────────────────────────────────────────────

    @on(Button.Pressed, "#run-queue-btn")
    def _on_run_queue(self) -> None:
        if self._is_worker_running:
            return
        self._is_worker_running = True
        self.query_one("#run-queue-btn", Button).disabled = True
        self.app.notify(t("queue_started"), severity="information")
        self._run_queue_worker()

    def _ui(self, fn, *args, **kwargs) -> None:
        """Run *fn* on the UI thread; a no-op once the app is gone (the worker may outlive the screen)."""
        try:
            self.app.call_from_thread(fn, *args, **kwargs)
        except Exception:
            logger.debug("UI call skipped: app already closed", exc_info=True)

    def _kill_child(self) -> None:
        """Stop the running job *and* whatever it spawned (ffmpeg, the downloader binaries)."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
            else:
                proc.terminate()
        except Exception:
            logger.exception("Could not stop queue child process")

    @work(thread=True, exclusive=True, group="queue_runner")
    def _run_queue_worker(self) -> None:
        processed = 0
        failures = 0
        error: str | None = None
        self._stop.clear()

        try:
            while not self._stop.is_set():
                # Re-read the queue files every cycle so items enqueued after "Run" are picked up.
                item, path = _claim_next_any(_all_queue_paths(), None)
                if item is None:
                    break

                processed += 1
                self._ui(self._refresh_queue)

                cmd = _child_command(item["argv"])
                log_start = 0
                if "--no-progress" not in cmd and "--plain-progress" not in cmd:
                    cmd.append("--plain-progress")  # live bars redrawn in a log file are unreadable
                try:
                    # The child must never write to our terminal: its progress bars would be drawn over the TUI.
                    with open(self._log_path(item["id"], create=True), "ab") as log:
                        log_start = log.seek(0, os.SEEK_END)
                        self._proc = subprocess.Popen(
                            cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        )
                        if self._stop.is_set():  # left the screen between spawn and now
                            self._kill_child()
                        rc = self._proc.wait()
                    status = "done" if rc == 0 else "failed"
                except Exception:
                    logger.exception(f"Error executing queued item {item.get('id')}")
                    rc = -1
                    status = "failed"
                finally:
                    self._proc = None

                if self._stop.is_set():
                    status, rc = "failed", -1  # left the screen mid-download: an error to retry later (Retry button)
                _finish_item(path, item["id"], status, rc)
                failures += status == "failed"
                if not self._stop.is_set():
                    self._tell_result(item, status == "failed", self._log_since(item["id"], log_start))
                self._ui(self._refresh_queue)
        except (Exception, SystemExit) as e:
            # _QueueLock raises SystemExit when the queue is busy; never let it kill the worker silently.
            logger.exception("Queue worker aborted")
            error = str(e) if isinstance(e, Exception) and str(e) else "queue is busy (stale .lock file in .cache/queue?)"
        finally:
            self._is_worker_running = False

        if self._stop.is_set():
            return
        if error:
            self._notify(t("queue_stopped", error=error), "error")
            self._ui(self._refresh_queue)
            return
        if processed:
            self._notify(t("queue_finished", done=processed - failures, failed=failures), "warning" if failures else "information")
        else:
            self._notify(t("queue_finished_empty"), "information")
        self._ui(self._refresh_queue)

    @on(Button.Pressed, "#remove-btn")
    def _on_remove(self) -> None:
        table = self.query_one("#queue-table", DataTable)
        if table.cursor_row is None or table.cursor_row >= len(self._loaded_items):
            return
        item, _ = self._loaded_items[table.cursor_row]
        item_id = item.get("id")
        if not item_id:
            return

        try:
            remove(item_id)
            self.app.notify(f"Removed item '{item_id}'", severity="information")
        except Exception as e:
            self.app.notify(f"Could not remove item: {e}", severity="error")
        self._refresh_queue()

    @on(Button.Pressed, "#retry-btn")
    def _on_retry(self) -> None:
        table = self.query_one("#queue-table", DataTable)
        if table.cursor_row is None or table.cursor_row >= len(self._loaded_items):
            return
        item, path = self._loaded_items[table.cursor_row]
        item_id = item.get("id")
        if not item_id or not path:
            return

        try:
            with _QueueLock(path):
                data = _load_queue(path)
                for it in data.get("items", []):
                    if it.get("id") == item_id:
                        it["status"] = "pending"
                        it["finished_at"] = None
                        it["returncode"] = None
                        break
                _save_queue(path, data)
            self.app.notify(f"Reset item '{item_id}' to pending", severity="information")
        except Exception as e:
            self.app.notify(f"Could not retry item: {e}", severity="error")
        self._refresh_queue()

    @on(Button.Pressed, "#clear-queue-btn")
    def _on_clear_queue(self) -> None:
        try:
            clear()
            self.app.notify("Cleared all queues", severity="information")
        except Exception as e:
            self.app.notify(f"Could not clear queue: {e}", severity="error")
        self._refresh_queue()

    @on(Button.Pressed, "#add-command-btn")
    def _on_add_command(self) -> None:
        self.app.push_screen(EnqueueModal(), callback=self._on_enqueue_modal_dismissed)

    def _on_enqueue_modal_dismissed(self, raw_cmd: str | None) -> None:
        if not raw_cmd:
            return
        try:
            argv = shlex.split(raw_cmd)
        except Exception as e:
            self.app.notify(f"Invalid command string: {e}", severity="error")
            return

        try:
            item = enqueue_argv(argv)
            self.app.notify(f"Enqueued job {item['id']}", severity="information")
        except Exception as e:
            self.app.notify(f"Enqueue failed: {e}", severity="error")

        self._refresh_queue()
