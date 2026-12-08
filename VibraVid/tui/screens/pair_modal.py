# 06.12.26

import logging
import uuid

from rich.markup import escape
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, RichLog, Static

from VibraVid.core.ui.pair_codes import pair_code_broker
from VibraVid.tui.i18n import t

logger = logging.getLogger(__name__)

GONE_CHECK_SECONDS = 0.5
POLL_WAIT_SECONDS = 1.0


def _plain(text) -> str:
    return Text.from_markup(str(text or "")).plain.strip()


def _code_lines(info: dict) -> tuple[str, str, str]:
    """(step, code, note) of a pair code, escaped for Static markup."""
    step = t("pair_open", url=f"[underline]{escape(str(info.get('url') or ''))}[/]")
    code = f"[b]{escape(str(info.get('code') or ''))}[/]"
    note = t("pair_valid_until", time=info["valid_until"]) if info.get("valid_until") else ""
    hint = t("pair_confirm_hint") if info.get("confirm") else t("pair_auto_hint")
    return step, code, f"{note}  {hint}".strip()


class PairCodeModal(ModalScreen[bool]):
    """A code a search/download waits on: True once entered, False when cancelled with Esc."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, info: dict) -> None:
        super().__init__()
        self._info = info
        self._dismissed = False

    def compose(self) -> ComposeResult:
        step, code, note = _code_lines(self._info)
        with Vertical(id="pair-modal-box"):
            yield Static(f"{t('pair_modal_title')} · {escape(str(self._info.get('service') or ''))}", classes="panel-title")
            if self._info.get("label"):
                yield Static(escape(str(self._info["label"])), classes="placeholder-hint")
            yield Static(step, classes="pair-step")
            yield Static(code, id="pair-code")
            yield Static(note, classes="placeholder-hint")
            with Horizontal(id="modal-buttons"):
                yield Button(t("cancel"), id="cancel-btn")

    def on_mount(self) -> None:
        self.set_interval(GONE_CHECK_SECONDS, self._close_when_entered)

    def _close_when_entered(self) -> None:
        key, code = self._info.get("key"), self._info.get("code")
        if not any(p.get("key") == key and p.get("code") == code for p in pair_code_broker.list_pending()):
            self._close(True)

    def _close(self, entered: bool) -> None:
        if not self._dismissed:
            self._dismissed = True
            self.dismiss(entered)

    @on(Button.Pressed, "#cancel-btn")
    def action_cancel(self) -> None:
        pair_code_broker.cancel(self._info.get("key", ""))
        self._close(False)


class ServiceLoginModal(ModalScreen[bool]):
    """The service's interactive login: True when it logged in, False when it failed or was cancelled."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, site: str) -> None:
        super().__init__()
        self._site = site
        self._job = None
        self._asked = None
        self._logged_in = False

    def compose(self) -> ComposeResult:
        with Vertical(id="pair-modal-box"):
            yield Static(f"{t('pair_device')} · {escape(self._site)}", classes="panel-title")
            yield RichLog(id="pair-log", wrap=True, markup=False, highlight=False)
            with Vertical(id="pair-code-box"):
                yield Static("", id="pair-step", classes="pair-step")
                yield Static("", id="pair-code")
                yield Static("", id="pair-note", classes="placeholder-hint")
            with Vertical(id="pair-ask-box"):
                yield Static("", id="pair-question")
                yield Input(id="pair-input")
                yield Button(t("pair_send"), id="send-btn", variant="primary")
            yield Static(t("pair_working"), id="pair-status", classes="placeholder-hint")
            with Horizontal(id="modal-buttons"):
                yield Button(t("cancel"), id="cancel-btn")
                yield Button(t("close"), id="close-btn", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#pair-code-box").display = False
        self.query_one("#pair-ask-box").display = False
        self.query_one("#close-btn").display = False
        self._run_login()

    @work(thread=True, exclusive=True)
    def _run_login(self) -> None:
        """Start the job, then poll it on this worker thread and paint each change on the UI thread."""
        from VibraVid.remote import isolation
        from VibraVid.remote.server import LoginJob, job_runner
        from VibraVid.services._base.site_extra_args import (
            get_site_interactive_login,
            interactive_login_available,
            resolve_persisted_site_options,
        )
        from VibraVid.tui.bridge import capture_stdio

        try:
            with capture_stdio():
                hook = get_site_interactive_login(self._site)
                options = resolve_persisted_site_options(self._site)
                available = hook is not None and interactive_login_available(self._site)
            if not available:
                raise RuntimeError(t("pair_unsupported", site=self._site))
            isolation.install_guards()
            job = LoginJob(uuid.uuid4().hex, "tui", "", None, job_runner(self._site, options, hook))
            self._job = job
            job.start()
        except Exception as exc:
            logger.exception("Interactive login of %s did not start", self._site)
            self.app.call_from_thread(self._apply, {"done": True, "error": str(exc), "output": []})
            return

        while True:
            state = job.poll(POLL_WAIT_SECONDS)
            if self._job is not job:  # cancelled
                return
            self.app.call_from_thread(self._apply, state)
            if state.get("done"):
                return

    def _apply(self, state: dict) -> None:
        if not self.is_attached:  # dismissed while the job was still answering
            return
        log = self.query_one("#pair-log", RichLog)
        status = self.query_one("#pair-status", Static)
        code_box = self.query_one("#pair-code-box")
        close_btn = self.query_one("#close-btn", Button)
        info = state.get("pair")
        prompt = state.get("prompt")
        error = state.get("error")

        for chunk in state.get("output") or []:
            log.write(Text.from_ansi(chunk.rstrip("\n")))

        code_box.display = bool(info)
        if info:
            step, code, note = _code_lines(info)
            self.query_one("#pair-step", Static).update(step)
            self.query_one("#pair-code", Static).update(code)
            self.query_one("#pair-note", Static).update(note)

        self._show_question(prompt)

        if not state.get("done"):
            status.update("" if prompt else t("pair_working"))
            return
        self._job = None
        self._logged_in = not error and state.get("result") is not False
        status.update(f"[green]{t('pair_done')}[/]" if self._logged_in else f"[red]{escape(t('pair_failed', error=error or '-'))}[/]")
        code_box.display = False
        self.query_one("#pair-ask-box").display = False
        self.query_one("#cancel-btn").display = False
        close_btn.display = True
        close_btn.focus()

    def _show_question(self, spec: dict | None) -> None:
        box = self.query_one("#pair-ask-box")
        field = self.query_one("#pair-input", Input)
        if not spec:
            box.display = False
            return
        if spec.get("seq") == self._asked:
            return
        question = _plain(spec.get("prompt")) or "?"
        error = _plain(spec.get("error"))
        default = spec.get("default") if spec.get("has_default") else None

        self._asked = spec.get("seq")
        if spec.get("choices"):
            question += f"  [{'/'.join(map(str, spec['choices']))}]"
        elif spec.get("kind") == "confirm":
            question += "  [y/n]"
        self.query_one("#pair-question", Static).update(escape(question) + (f"\n[red]{escape(error)}[/]" if error else ""))
        field.password = bool(spec.get("password"))
        field.value = "" if default is None or isinstance(default, bool) else str(default)
        box.display = True
        field.focus()

    def _send(self) -> None:
        from VibraVid.remote.models import RemoteError

        if self._job is None:
            return
        try:
            self._job.answer(self.query_one("#pair-input", Input).value)
        except RemoteError as exc:
            self.app.notify(str(exc), severity="warning")
            return
        self.query_one("#pair-ask-box").display = False

    @on(Button.Pressed, "#send-btn")
    def _on_send(self) -> None:
        self._send()

    @on(Input.Submitted, "#pair-input")
    def _on_submitted(self) -> None:
        self._send()

    @on(Button.Pressed, "#close-btn")
    def _on_close(self) -> None:
        self.dismiss(self._logged_in)

    @on(Button.Pressed, "#cancel-btn")
    def action_cancel(self) -> None:
        job, self._job = self._job, None
        if job is not None:
            job.abort()
        self.dismiss(self._logged_in if job is None else False)
