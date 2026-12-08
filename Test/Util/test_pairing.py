# 06.12.26

"""``CodePairing`` (VibraVid/services/_base/pairing.py) and the pair code channel (VibraVid/core/ui/pair_codes.py):
the code reaches whoever listens on the thread, polling stops when approved, expired or cancelled, and a pairing
nobody could see is refused instead of waiting minutes for nothing."""

import io
import time

import pytest

from VibraVid.core.ui import pair_codes
from VibraVid.core.ui.pair_codes import BrokerSink, bind_pair_sink, can_pair, current_pair_sink, pair_code_broker
from VibraVid.services._base import pairing
from VibraVid.services._base.pairing import CodePairing, PairCode, PairingCancelled, PairingError


class FakePairing(CodePairing):
    """Approved after *pending* checks; the result goes through on_success."""

    service = "Fake TV"

    def __init__(self, pending=0, result="TOKEN", expires_in=5.0, approve=False):
        self.pending, self.result, self.expires = pending, result, expires_in
        self.approve = approve
        self.requested = 0
        self.checks = 0
        self.saved = None

    def request_code(self) -> PairCode:
        self.requested += 1
        return PairCode("AB12CD", "https://fake.example/tv", time.time() + self.expires, 0.01, {"device_code": "SECRET"})

    def check(self, pair):
        self.checks += 1
        assert pair.data["device_code"] == "SECRET"
        return None if self.checks <= self.pending else self.result

    def on_success(self, result):
        self.saved = result

    def auto_approve(self, pair):
        return self.approve


class RecordingSink:
    def __init__(self, cancel_after=None):
        self.shown, self.cleared, self.calls = [], 0, 0
        self.cancel_after = cancel_after

    def show(self, info):
        self.shown.append(info)

    def clear(self):
        self.cleared += 1

    def cancelled(self):
        self.calls += 1
        return self.cancel_after is not None and self.calls > self.cancel_after


@pytest.fixture
def no_console(monkeypatch):
    """As in the web GUI under Docker or a remote server: stdin is no terminal."""
    monkeypatch.setattr(pair_codes.sys, "stdin", io.StringIO())


@pytest.fixture(autouse=True)
def _empty_broker():
    for info in pair_code_broker.list_pending():
        pair_code_broker.clear(info["key"])
    yield
    for info in pair_code_broker.list_pending():
        pair_code_broker.clear(info["key"])


# ── CodePairing ───────────────────────────────────────────────────────────────

def test_the_code_reaches_the_sink_and_the_result_is_stored(no_console):
    sink, flow = RecordingSink(), FakePairing(pending=3)

    with bind_pair_sink(sink):
        assert flow.run() == "TOKEN"

    assert flow.saved == "TOKEN" and flow.checks == 4
    assert len(sink.shown) == 1 and sink.cleared == 1
    info = sink.shown[0]
    assert info["service"] == "Fake TV" and info["code"] == "AB12CD" and info["url"] == "https://fake.example/tv"
    assert info["valid_until"] and info["confirm"] is False
    assert "SECRET" not in repr(info)  # the polling secrets never leave the service


def test_the_code_is_printed_on_the_console_too(no_console, capsys):
    with bind_pair_sink(RecordingSink()):
        FakePairing().run()

    out = capsys.readouterr().out
    assert "AB12CD" in out and "https://fake.example/tv" in out


def test_an_expired_code_raises_and_is_removed_from_the_sink(no_console):
    sink, flow = RecordingSink(), FakePairing(pending=10**6, expires_in=0.05)

    with bind_pair_sink(sink), pytest.raises(PairingError, match="expired"):
        flow.run()

    assert sink.cleared == 1 and flow.saved is None


def test_cancelling_from_the_sink_stops_the_polling(no_console):
    sink, flow = RecordingSink(cancel_after=2), FakePairing(pending=10**6)

    with bind_pair_sink(sink), pytest.raises(PairingCancelled):
        flow.run()

    assert sink.cleared == 1 and flow.saved is None


def test_a_check_that_raises_ends_the_pairing(no_console):
    class Refused(FakePairing):
        def check(self, pair):
            raise RuntimeError("refused by the service")

    sink = RecordingSink()
    with bind_pair_sink(sink), pytest.raises(RuntimeError, match="refused"):
        Refused().run()
    assert sink.cleared == 1


def test_nobody_to_see_the_code_refuses_before_asking_for_one(no_console):
    flow = FakePairing()

    with pytest.raises(PairingError, match="pair device"):
        flow.run()

    assert flow.requested == 0


def test_a_terminal_is_enough_to_pair(monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(pair_codes.sys, "stdin", Tty())
    assert current_pair_sink() is None and can_pair()
    assert FakePairing().run() == "TOKEN"


def test_auto_approved_codes_are_not_shown(no_console):
    sink = RecordingSink()

    with bind_pair_sink(sink):
        assert FakePairing(approve=True).run() == "TOKEN"

    assert sink.shown == [] and sink.cleared == 1


def test_confirm_mode_asks_once_then_checks_once(no_console, monkeypatch):
    asked = []
    monkeypatch.setattr(pairing.Prompt, "ask", classmethod(lambda cls, prompt, **kw: asked.append(prompt) or ""))

    class Confirmed(FakePairing):
        confirm = True

    sink, flow = RecordingSink(), Confirmed()
    with bind_pair_sink(sink):
        assert flow.run() == "TOKEN"
    assert len(asked) == 1 and flow.checks == 1 and sink.shown[0]["confirm"] is True

    with bind_pair_sink(RecordingSink()), pytest.raises(PairingError, match="did not accept"):
        Confirmed(pending=1).run()


def test_expires_in_falls_back_to_the_class_timeout():
    flow = FakePairing()
    now = time.time()
    assert flow.expires_in(60) == pytest.approx(now + 60, abs=1)
    assert flow.expires_in(None) == pytest.approx(now + flow.timeout, abs=1)
    assert flow.expires_in("bad") == pytest.approx(now + flow.timeout, abs=1)


# ── the channel ───────────────────────────────────────────────────────────────

def test_sinks_are_per_thread_and_nest():
    outer, inner = RecordingSink(), RecordingSink()
    with bind_pair_sink(outer):
        with bind_pair_sink(inner):
            assert current_pair_sink() is inner
        assert current_pair_sink() is outer
    assert current_pair_sink() is None


def test_broker_sink_lists_the_code_until_it_is_cleared(no_console):
    seen = []

    class Watched(FakePairing):
        def check(self, pair):
            seen.append(pair_code_broker.list_pending())
            return super().check(pair)

    with bind_pair_sink(BrokerSink("dl-1", "Some Film")):
        Watched(pending=1).run()

    listed = seen[0]
    assert [(p["key"], p["label"], p["code"]) for p in listed] == [("dl-1", "Some Film", "AB12CD")]
    assert pair_code_broker.list_pending() == []


def test_broker_cancel_reaches_the_pairing(no_console):
    class CancelledByUser(FakePairing):
        def check(self, pair):
            pair_code_broker.cancel("dl-2")
            return None

    with bind_pair_sink(BrokerSink("dl-2", "x")), pytest.raises(PairingCancelled):
        CancelledByUser().run()
    assert not pair_code_broker.is_cancelled("dl-2") and pair_code_broker.list_pending() == []


def test_broker_sink_also_obeys_its_own_stop_callback():
    assert BrokerSink("a", is_cancelled=lambda: True).cancelled()
    assert not BrokerSink("b", is_cancelled=lambda: 1 / 0).cancelled()  # a broken callback never cancels by accident
    assert not pair_code_broker.cancel("nobody")


# ── which services get the button ─────────────────────────────────────────────

def test_mediaset_pairs_only_where_a_tv_login_exists():
    from VibraVid.services import mediasetinfinity

    assert mediasetinfinity.interactive_login_available({}) is True  # --country defaults to it
    assert mediasetinfinity.interactive_login_available({"country": "it"}) is True
    assert mediasetinfinity.interactive_login_available({"country": "es"}) is False


def test_site_can_pair_needs_the_hook_and_its_availability(monkeypatch):
    from VibraVid.services._base import site_extra_args

    monkeypatch.setattr(site_extra_args, "get_site_interactive_login", lambda site: (lambda: True) if site != "raiplay" else None)
    monkeypatch.setattr(site_extra_args, "interactive_login_available", lambda site: site != "mediasetinfinity")

    assert site_extra_args.site_can_pair("crunchyroll") is True
    assert site_extra_args.site_can_pair("mediasetinfinity") is False
    assert site_extra_args.site_can_pair("raiplay") is False
