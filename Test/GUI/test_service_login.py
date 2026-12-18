# 06.12.26
# ruff: noqa: E402

"""'Log in / pair device' in the web GUI: a service's interactive_login() runs on the GUI host and its questions and
TV pair code reach the browser (views/service_login.py); a code a download waits on shows on the Downloads page.
No provider network calls."""

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "GUI"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django

django.setup()

import pytest
from django.core.management import call_command
from django.test import Client
from rich.console import Console
from rich.prompt import Prompt

from searchapp.views import service_login
from VibraVid.core.ui.pair_codes import pair_code_broker
from VibraVid.remote.server import LoginJob
from VibraVid.services._base.pairing import CodePairing, PairCode

START_URL = "/api/service-login/"


class FakePairing(CodePairing):
    service = "Fake TV"

    def __init__(self, approved):
        self.approved = approved

    def request_code(self):
        return PairCode("WXYZ12", "https://fake.example/activate", time.time() + 30, 0.02, {"secret": "S"})

    def check(self, pair):
        return "TOKEN" if self.approved() else None


class FakeService:
    """interactive_login() of a pairing service: one question, a code, then success (or a failure)."""

    def __init__(self, fail=False):
        self.fail = fail
        self.region = None
        self.approved = False

    def __call__(self):
        Console().print("[green]Starting[/green] the login")
        self.region = Prompt.ask("Region", choices=["it", "us"], default="it")
        token = FakePairing(lambda: self.approved).run()
        if self.fail:
            raise RuntimeError("the account has no subscription")
        print(f"token {token} saved")
        return True


@pytest.fixture(scope="module")
def client():
    call_command("migrate", verbosity=0)
    return Client(HTTP_HOST="localhost")


@pytest.fixture
def service(monkeypatch):
    fake = FakeService()
    hooks = {"fakesvc": fake}
    monkeypatch.setattr(service_login, "get_site_interactive_login", lambda site: hooks.get(site))
    monkeypatch.setattr(service_login, "resolve_persisted_site_options", lambda site: {})
    monkeypatch.setattr(service_login, "_site_jobs", {})
    started = []
    original_start = LoginJob.start
    monkeypatch.setattr(LoginJob, "start", lambda self: (started.append(self), original_start(self))[1])
    yield fake
    for job in started:  # every job ends with its test
        job.abort()


def _poll(client, job_id, until, wait=1):
    for _ in range(100):
        state = client.get(f"/api/service-login/{job_id}/?wait={wait}").json()
        if until(state):
            return state
    raise AssertionError("the login never reached the expected state")


def test_question_code_and_result_reach_the_browser(client, service):
    response = client.post(START_URL, {"site": "fakesvc"}, content_type="application/json")
    assert response.status_code == 200
    job_id = response.json()["job_id"]

    asked = _poll(client, job_id, lambda s: s["prompt"])
    assert asked["prompt"]["prompt"] == "Region" and asked["prompt"]["choices"] == ["it", "us"]
    assert "Starting" in asked["output_html"] and "<span" in asked["output_html"]  # rich output, as HTML
    assert client.post(f"/api/service-login/{job_id}/answer/", {"answer": "us"}, content_type="application/json").json() == {"accepted": True}

    coded = _poll(client, job_id, lambda s: s["pair"])
    assert coded["pair"]["code"] == "WXYZ12" and coded["pair"]["url"] == "https://fake.example/activate"
    assert "secret" not in str(coded["pair"]).lower()
    assert service.region == "us"

    service.approved = True
    final = _poll(client, job_id, lambda s: s["done"])
    assert final["status"] == "done" and final["result"] is True and final["error"] is None and final["pair"] is None
    assert client.get(f"/api/service-login/{job_id}/").status_code == 404  # closed once the browser had the answer


def test_links_in_the_output_are_clickable_and_text_is_escaped():
    html = service_login._output_html(["Open https://fake.example/tv?a=1&b=2 <script>alert(1)</script>\n"])

    assert '<a href="https://fake.example/tv?a=1&amp;b=2"' in html
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_each_printed_line_stays_on_its_own_line():
    html = service_login._output_html(["\x1b[36m[+]\x1b[0m Try refresh token...\n", "[+] Enter the code X\n"])

    assert "Try refresh token...\n" in html.replace("</span>", "")


def test_a_failed_login_reports_its_error(client, service):
    service.fail = True
    service.approved = True
    job_id = client.post(START_URL, {"site": "fakesvc"}, content_type="application/json").json()["job_id"]
    _poll(client, job_id, lambda s: s["prompt"])
    client.post(f"/api/service-login/{job_id}/answer/", {"answer": ""}, content_type="application/json")

    final = _poll(client, job_id, lambda s: s["done"])
    assert final["status"] == "failed" and "no subscription" in final["error"]


def test_starting_twice_hands_back_the_running_login(client, service):
    first = client.post(START_URL, {"site": "fakesvc"}, content_type="application/json").json()
    again = client.post(START_URL, {"site": "fakesvc"}, content_type="application/json").json()

    assert again == {"job_id": first["job_id"], "resumed": True}


def test_cancel_stops_the_login(client, service):
    job_id = client.post(START_URL, {"site": "fakesvc"}, content_type="application/json").json()["job_id"]
    _poll(client, job_id, lambda s: s["prompt"])

    assert client.delete(f"/api/service-login/{job_id}/").json() == {"cancelled": True}
    assert client.get(f"/api/service-login/{job_id}/").status_code == 404
    assert client.post(START_URL, {"site": "fakesvc"}, content_type="application/json").json()["job_id"] != job_id


def test_sites_without_an_interactive_login_are_refused(client, service):
    assert client.post(START_URL, {"site": "raiplay"}, content_type="application/json").status_code == 404
    assert client.post(START_URL, {}, content_type="application/json").status_code == 400
    assert client.post("/api/service-login/nope/answer/", {"answer": "x"}, content_type="application/json").status_code == 404


def test_a_code_a_download_waits_on_is_listed_on_the_downloads_page(client):
    pair_code_broker.publish("dl-42", {"service": "Prime Video", "code": "QWERTY", "url": "https://www.primevideo.com/mytv", "valid_until": "21:30", "label": "Some Film"})
    try:
        pending = client.get("/api/get-downloads/").json()["pending_pairs"]
    finally:
        pair_code_broker.clear("dl-42")

    assert pending == [{
        "service": "Prime Video", "code": "QWERTY", "url": "https://www.primevideo.com/mytv", "valid_until": "21:30",
        "label": "Some Film", "key": "dl-42", "download_id": "dl-42", "title": "Some Film",
    }]
    assert client.get("/api/get-downloads/").json()["pending_pairs"] == []


def test_site_options_say_which_services_can_pair(client, monkeypatch):
    from VibraVid.services._base import site_extra_args

    monkeypatch.setattr(site_extra_args, "get_site_interactive_login", lambda site: (lambda: True) if site == "crunchyroll" else None)
    monkeypatch.setattr("searchapp.views._shared.get_site_extra_args_schema", lambda site: [])
    monkeypatch.setattr("searchapp.views._shared.get_site_login_status", lambda site: None)
    monkeypatch.setattr(
        site_extra_args,
        "get_site_session_info",
        lambda site: {"active_login": "tv", "has_session": True, "can_logout": True}
        if site == "crunchyroll"
        else {"active_login": None, "has_session": False, "can_logout": False},
    )

    cr = client.get("/api/site-cli-options/?site=crunchyroll").json()
    rp = client.get("/api/site-cli-options/?site=raiplay").json()
    assert cr["can_pair"] is True and cr["session"] == {"active_login": "tv", "has_session": True, "can_logout": True}
    assert rp["can_pair"] is False and rp["session"] == {"active_login": None, "has_session": False, "can_logout": False}


def test_service_logout_clears_session_and_returns_refreshed_state(client, monkeypatch):
    state = {"logged_out": [], "reloaded": 0}
    monkeypatch.setattr(service_login, "run_site_logout", lambda site: state["logged_out"].append(site) or True)
    monkeypatch.setattr(service_login.config_manager, "reload_login_only", lambda: state.__setitem__("reloaded", state["reloaded"] + 1))
    monkeypatch.setattr(service_login, "get_site_login_status", lambda site: {"need": "optional", "present": False, "missing": [], "keys": []})
    monkeypatch.setattr(service_login, "get_site_session_info", lambda site: {"active_login": None, "has_session": False, "can_logout": False})

    resp = client.post("/api/service-logout/", {"site": "crunchyroll"}, content_type="application/json")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["site"] == "crunchyroll"
    assert body["session"] == {"active_login": None, "has_session": False, "can_logout": False}
    assert state["logged_out"] == ["crunchyroll"]
    assert state["reloaded"] == 1


def test_service_logout_rejects_missing_site(client):
    assert client.post("/api/service-logout/", {}, content_type="application/json").status_code == 400
