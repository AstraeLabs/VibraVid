# 06.12.26

import time
from dataclasses import dataclass, field

from rich.console import Console
from rich.markup import escape
from rich.prompt import Prompt

from VibraVid.core.ui.pair_codes import can_pair, current_pair_sink

DEFAULT_TIMEOUT = 300.0
CANCEL_CHECK_SECONDS = 0.25
NO_VIEWER = "{service} needs a pair code but nobody can see it here: use 'Log in / pair device' in the web GUI or the TUI, or run the CLI in a terminal"

console = Console(highlight=False)


@dataclass
class PairCode:
    """A code to enter on another device. ``data`` holds what the service needs to poll (device code, poll URL...)."""
    code: str
    url: str
    expires_at: float
    interval: float = 5.0
    data: dict = field(default_factory=dict)

    @property
    def valid_until(self) -> str:
        return time.strftime("%H:%M", time.localtime(self.expires_at))

    def info(self, service: str, confirm: bool = False) -> dict:
        """What a GUI/TUI shows: never the polling secrets in ``data``."""
        return {
            "service": service,
            "code": self.code,
            "url": self.url,
            "expires_at": self.expires_at,
            "valid_until": self.valid_until,
            "confirm": confirm,
        }


class PairingError(RuntimeError):
    """The pair code could not be shown, was refused, or was not entered in time."""


class PairingCancelled(PairingError):
    """The user cancelled the pairing from the GUI or the TUI."""


class CodePairing:
    """Device-code login. Subclasses implement ``request_code`` and ``check``; ``on_success`` and ``auto_approve`` are optional."""
    service = ""
    confirm = False  # True: the service has no polling, the user confirms once the code is entered, then check() runs once
    confirm_prompt = "Press Enter after entering the code"
    timeout = DEFAULT_TIMEOUT  # for services whose code response has no expiry

    def request_code(self) -> PairCode:
        raise NotImplementedError

    def check(self, pair: PairCode):
        """The login result once the code was entered, ``None`` while still waiting; raise when the service refuses it."""
        raise NotImplementedError

    def on_success(self, result) -> None:
        return None

    def auto_approve(self, pair: PairCode) -> bool:
        """Approve the code without the user (e.g. with a web session already logged in); True skips showing it."""
        return False

    def expires_in(self, seconds) -> float:
        """``expires_at`` for a code valid *seconds* from now (this class's ``timeout`` when the service gives none)."""
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = 0.0
        return time.time() + (seconds if seconds > 0 else self.timeout)

    def run(self):
        """Pair: returns ``check()``'s result once the code is entered; raises ``PairingError`` otherwise."""
        name = self.service or "This service"
        sink = current_pair_sink()
        if not can_pair():
            raise PairingError(NO_VIEWER.format(service=name))

        pair = self.request_code()
        try:
            if self.auto_approve(pair):
                console.print(f"[cyan][+][/cyan] [white]{escape(name)} code activated automatically[/white]")
            else:
                console.print(
                    f"[cyan][+][/cyan] [white]Enter the code[/white] [bold green]{escape(pair.code)}[/bold green] "
                    f"[white]on[/white] [cyan]{escape(pair.url)}[/cyan] [white](valid until {pair.valid_until})[/white]"
                )
                if sink is not None:
                    sink.show(pair.info(name, self.confirm))
            result = self._wait_confirmed(pair, sink) if self.confirm else self._poll(pair, sink)
        finally:
            if sink is not None:
                sink.clear()

        self.on_success(result)
        return result

    def _poll(self, pair: PairCode, sink):
        while time.time() < pair.expires_at:
            self._sleep(pair.interval, pair.expires_at, sink)
            result = self.check(pair)
            if result is not None:
                return result
        raise PairingError(f"{self.service or 'The'} pair code expired before it was entered")

    def _wait_confirmed(self, pair: PairCode, sink):
        Prompt.ask(self.confirm_prompt, default="")
        self._raise_if_cancelled(sink)
        result = self.check(pair)
        if result is None:
            raise PairingError(f"{self.service or 'The service'} did not accept the code (was it entered?)")
        return result

    @staticmethod
    def _raise_if_cancelled(sink) -> None:
        if sink is not None and sink.cancelled():
            raise PairingCancelled("Pairing cancelled")

    def _sleep(self, seconds: float, deadline: float, sink) -> None:
        end = min(time.time() + max(float(seconds), 0.0), deadline)
        while True:
            self._raise_if_cancelled(sink)
            remaining = end - time.time()
            if remaining <= 0:
                return
            time.sleep(min(remaining, CANCEL_CHECK_SECONDS))
