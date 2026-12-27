# 14.12.26
# ruff: noqa: E402

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUI_DIR = ROOT / "GUI"
for path in (ROOT, GUI_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django

django.setup()

import pytest
from django.core.management import call_command
from django.test import Client

from searchapp import security
from searchapp.models import NotificationMark
from searchapp.views import dashboard

from VibraVid.core.ui.tracker import context_tracker
from VibraVid.utils import hooks

LIST_URL = "/api/notifications/"
SEEN_URL = "/api/notifications/seen/"
CLEAR_URL = "/api/notifications/clear/"
OLD = [
    {"id": "a", "title": "Old Film", "site": "test", "status": "completed", "end_time": 100.0, "path": "C:/secret/old.mkv"},
    {"id": "b", "title": "Stopped", "site": "test", "status": "cancelled", "end_time": 110.0},
]


@pytest.fixture
def client():
    call_command("migrate", verbosity=0)
    NotificationMark.objects.all().delete()
    return Client(HTTP_HOST="localhost")


@pytest.fixture
def history(monkeypatch):
    entries = list(OLD)
    monkeypatch.setattr(dashboard.download_tracker, "get_history", lambda: list(reversed(entries)))
    return entries


def _post(client, body):
    return client.post(SEEN_URL, data=json.dumps(body), content_type="application/json")


@pytest.mark.usefixtures("history")
def test_what_was_already_there_counts_as_seen(client):
    data = client.get(LIST_URL).json()

    assert data["unseen"] == 0
    assert [item["id"] for item in data["items"]] == ["a"]  # a cancelled download is no news
    assert data["items"][0]["seen"] is True
    assert "path" not in data["items"][0]


def test_new_downloads_are_counted_on_every_device(client, history):
    client.get(LIST_URL)
    history.append({"id": "c", "title": "Show", "season": "1", "episode": "2", "site": "test", "status": "completed", "end_time": 200.0})
    history.append({"id": "d", "title": "Broken", "site": "test", "status": "failed", "end_time": 300.0, "error": "x" * 500})
    history.append({"id": "e", "title": "Stale", "site": "test", "status": "timed_out", "end_time": 250.0})

    data = Client(HTTP_HOST="localhost").get(LIST_URL).json()  # another browser sees the same

    assert data["unseen"] == 3
    assert [item["id"] for item in data["items"]] == ["d", "e", "c", "a"]  # newest first
    assert [item["status"] for item in data["items"]] == ["failed", "failed", "completed", "completed"]
    assert len(data["items"][0]["error"]) == dashboard.NOTICE_ERROR_CHARS
    assert [item["seen"] for item in data["items"]] == [False, False, False, True]


def test_a_file_already_there_rings_but_is_not_a_failure(client, history):
    client.get(LIST_URL)
    history.append({"id": "s", "title": "Again", "site": "test", "status": "skipped", "end_time": 400.0, "error": "File already exists", "path": "C:/media/Again.mkv"})

    data = client.get(LIST_URL).json()

    assert data["unseen"] == 1
    assert (data["items"][0]["status"], data["items"][0]["error"]) == ("skipped", "File already exists")
    assert "path" not in data["items"][0]


def test_titles_added_to_jellyfin_say_so(client, history):
    history.append({"id": "j", "title": "Streamed", "site": "test", "status": "completed", "end_time": 200.0, "path": "C:/library/Streamed.strm"})
    history.append({"id": "k", "title": "Protected", "site": "test", "status": "failed", "end_time": 210.0, "jellyfin": True, "error": "no"})
    items = {item["id"]: item for item in client.get(LIST_URL).json()["items"]}

    assert items["j"]["jellyfin"] is True and items["k"]["jellyfin"] is True and items["a"]["jellyfin"] is False
    assert "path" not in items["j"]


def test_seen_moves_forward_only_and_never_past_the_newest(client, history):
    client.get(LIST_URL)
    history.append({"id": "c", "title": "One", "site": "test", "status": "completed", "end_time": 200.0})
    history.append({"id": "d", "title": "Two", "site": "test", "status": "completed", "end_time": 300.0})

    assert _post(client, {"until": 200.0}).json()["unseen"] == 1
    assert _post(client, {"until": 150.0}).json()["unseen"] == 1  # an older mark does not bring them back
    assert _post(client, {"until": 10**12}).json()["unseen"] == 0
    assert NotificationMark.objects.get().seen_until == 300.0  # a download finishing later is still news

    history.append({"id": "e", "title": "Three", "site": "test", "status": "completed", "end_time": 400.0})
    assert client.get(LIST_URL).json()["unseen"] == 1


@pytest.mark.usefixtures("history")
@pytest.mark.parametrize("body", [{}, {"until": "soon"}, {"until": None}, {"until": float("inf")}, [1]])
def test_seen_needs_a_number(client, body):
    response = client.post(SEEN_URL, data=json.dumps(body), content_type="application/json")

    assert response.status_code == 400


@pytest.mark.usefixtures("history")
def test_methods(client):
    assert client.post(LIST_URL).status_code == 405
    assert client.get(SEEN_URL).status_code == 405
    assert client.get(CLEAR_URL).status_code == 405


def test_clear_hides_existing_notifications_without_touching_future_ones(client, history):
    client.get(LIST_URL)
    history.append({"id": "c", "title": "One", "site": "test", "status": "completed", "end_time": 200.0})

    cleared = client.post(CLEAR_URL, data="{}", content_type="application/json").json()
    assert cleared == {"status": "success", "unseen": 0, "items": []}

    after = Client(HTTP_HOST="localhost").get(LIST_URL).json()
    assert after == {"unseen": 0, "items": []}
    assert len(history) == 3  # download history itself is untouched

    history.append({"id": "d", "title": "Two", "site": "test", "status": "completed", "end_time": 300.0})
    later = client.get(LIST_URL).json()
    assert later["unseen"] == 1
    assert [item["id"] for item in later["items"]] == ["d"]


@pytest.mark.usefixtures("history")
def test_login_is_needed_when_the_gui_has_one(client, monkeypatch):
    monkeypatch.setattr(security, "gui_auth_enabled", lambda: True)

    assert client.get(LIST_URL).status_code == 401


@pytest.mark.usefixtures("history")
def test_the_bell_sits_next_to_the_language(client):
    page = client.get("/downloads/").content.decode()

    assert page.index('id="cn-bell"') < page.index("cn-lang")
    assert 'id="cn-bell-clear"' in page
    assert "searchapp/notify.js" in page



def test_the_history_remembers_a_jellyfin_addition(monkeypatch):
    tracker = dashboard.download_tracker
    monkeypatch.setattr(hooks, "execute_hooks", lambda *a, **k: None)  # never the hooks of the local config
    for name in ("downloads", "stop_events", "active_processes"):
        monkeypatch.setattr(tracker, name, {})

    context_tracker.strm = {"site": "test", "payload": {}}
    try:
        tracker.start_download("strm-1", "Title", "test")
    finally:
        context_tracker.strm = None
    tracker.start_download("dl-1", "Title", "test")

    assert tracker.downloads["strm-1"]["jellyfin"] is True
    assert tracker.downloads["dl-1"]["jellyfin"] is False
