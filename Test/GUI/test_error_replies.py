# 14.12.26
# ruff: noqa: E402

import json
import os
import sys
import types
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

from searchapp import self_update
from searchapp.views import restream as restream_views
from searchapp.views import service_login
from VibraVid.remote.models import RemoteError
from VibraVid.restream.items import RestreamError
from VibraVid.restream.session import StreamSession

SECRET = "token=SECRET-123 at C:/private/path"


def _boom(*_):
    raise RuntimeError(SECRET)


@pytest.fixture
def client():
    call_command("migrate", verbosity=0)
    return Client(HTTP_HOST="localhost")


def test_site_options(client, monkeypatch):
    monkeypatch.setattr("searchapp.views._shared.get_site_extra_args_schema", _boom)
    response = client.get("/api/site-cli-options/", {"site": "fakesite"})

    assert response.status_code == 500
    assert "SECRET" not in response.content.decode()
    assert "Logs" in response.json()["error"]


def test_self_update_raising(client, monkeypatch):
    monkeypatch.setattr(self_update, "perform_update", _boom)
    response = client.post("/api/version/update/")

    assert response.status_code == 500
    assert "SECRET" not in response.content.decode()


@pytest.mark.parametrize("detail", [RuntimeError(SECRET), SECRET])
def test_self_update_steps_keep_the_detail_in_the_log(detail, caplog):
    result = self_update._failed("git pull failed", detail)

    assert result == {"success": False, "message": "git pull failed: details in the Logs page"}
    assert "SECRET" in caplog.text


def test_service_login_that_cannot_load(client, monkeypatch):
    monkeypatch.setattr(service_login, "get_site_interactive_login", _boom)
    response = client.post("/api/service-login/", data=json.dumps({"site": "fakesite"}), content_type="application/json")

    assert response.status_code == 500
    assert "SECRET" not in response.content.decode()


def test_service_login_errors_of_ours_are_shown(client):
    response = client.get("/api/service-login/0123456789abcdef/", {"wait": "0"})

    assert response.status_code == 404
    assert response.json()["error"] == "login not found or expired"  # a text of ours, shown as it was


def test_remote_and_restream_errors_keep_their_own_text():
    assert RemoteError("session not found or expired", 404).message == "session not found or expired"
    assert RestreamError("unknown title", 404).message == "unknown title"


def test_player_gets_no_exception_text(client, monkeypatch):
    stream = StreamSession(types.SimpleNamespace(site="fakesite", title="Film"), _boom)
    monkeypatch.setattr(restream_views, "enabled", lambda: True)
    monkeypatch.setattr(restream_views, "get_session", lambda *_: stream)
    response = client.get("/stream/0123456789abcdef0123456789abcdef/play.m3u8")

    assert response.status_code == 502
    assert "SECRET" not in response.content.decode()
    assert response.content.decode() == "fakesite could not give this title: see the VibraVid log"
