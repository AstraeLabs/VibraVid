# 06.12.26

import threading
import time

import pytest
from rich.prompt import Prompt

from VibraVid.core.ui.pair_codes import BrokerSink, bind_pair_sink, pair_code_broker
from VibraVid.services._base import site_extra_args
from VibraVid.services._base.pairing import CodePairing, PairCode, PairingCancelled
from VibraVid.tui.app import VibraVidApp
from VibraVid.tui.screens.pair_modal import PairCodeModal, ServiceLoginModal


class FakePairing(CodePairing):
    service = "Fake TV"

    def __init__(self, approved):
        self.approved = approved

    def request_code(self):
        return PairCode("TUI123", "https://fake.example/tv", time.time() + 30, 0.02)

    def check(self, pair):
        return "TOKEN" if self.approved() else None


async def _wait_for(pilot, condition, tries=60):
    for _ in range(tries):
        await pilot.pause(0.1)
        if condition():
            return True
    return False


@pytest.mark.anyio
async def test_a_search_waiting_on_a_code_shows_it_until_it_is_entered():
    app = VibraVidApp()
    approved = threading.Event()
    result = {}

    def worker():
        with bind_pair_sink(BrokerSink("search-1", "crunchyroll: naruto")):
            result["token"] = FakePairing(approved.is_set).run()

    async with app.run_test(size=(120, 40)) as pilot:
        thread = threading.Thread(target=worker)
        thread.start()
        assert await _wait_for(pilot, lambda: isinstance(app.screen, PairCodeModal))
        assert "TUI123" in str(app.screen.query_one("#pair-code").render())

        approved.set()
        assert await _wait_for(pilot, lambda: not isinstance(app.screen, PairCodeModal))
        thread.join(5)

    assert result["token"] == "TOKEN"


@pytest.mark.anyio
async def test_escape_cancels_the_pairing():
    app = VibraVidApp()
    errors = []

    def worker():
        try:
            with bind_pair_sink(BrokerSink("dl-9", "Some Film")):
                FakePairing(lambda: False).run()
        except Exception as exc:
            errors.append(exc)

    async with app.run_test(size=(120, 40)) as pilot:
        thread = threading.Thread(target=worker)
        thread.start()
        assert await _wait_for(pilot, lambda: isinstance(app.screen, PairCodeModal))
        await pilot.press("escape")
        thread.join(5)

    assert len(errors) == 1 and isinstance(errors[0], PairingCancelled)
    assert pair_code_broker.list_pending() == []


@pytest.mark.anyio
async def test_settings_login_relays_questions_and_the_code(monkeypatch):
    approved = threading.Event()
    seen = {}

    def hook():
        seen["region"] = Prompt.ask("Region", choices=["it", "us"], default="it")
        return FakePairing(approved.is_set).run() == "TOKEN"

    monkeypatch.setattr(site_extra_args, "get_site_interactive_login", lambda site: hook if site == "fakesvc" else None)
    monkeypatch.setattr(site_extra_args, "resolve_persisted_site_options", lambda site: {})
    app = VibraVidApp()
    closed = {}

    async with app.run_test(size=(120, 40)) as pilot:
        app.push_screen(ServiceLoginModal("fakesvc"), lambda ok: closed.setdefault("ok", ok))
        modal = app.screen
        assert await _wait_for(pilot, lambda: modal.query_one("#pair-ask-box").display)
        assert "Region" in str(modal.query_one("#pair-question").render())
        assert modal.query_one("#pair-input").value == "it"

        modal.query_one("#pair-input").value = "us"
        await pilot.click("#send-btn")
        assert await _wait_for(pilot, lambda: modal.query_one("#pair-code-box").display)
        assert "TUI123" in str(modal.query_one("#pair-code").render())

        approved.set()
        assert await _wait_for(pilot, lambda: modal.query_one("#close-btn").display)
        await pilot.click("#close-btn")
        await pilot.pause(0.2)

    assert seen["region"] == "us" and closed["ok"] is True
