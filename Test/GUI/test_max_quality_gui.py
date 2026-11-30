# 30.11.26
# ruff: noqa: E402

import json
import os
import re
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
from django.template.loader import render_to_string
from django.test import Client

from searchapp import views, watchlist_auto
from searchapp.models import WatchlistItem
from VibraVid.utils import config_manager

STATIC = GUI_DIR / "searchapp" / "static" / "searchapp"


@pytest.fixture(scope="module")
def client():
    call_command("migrate", verbosity=0)
    return Client(HTTP_HOST="localhost")


@pytest.fixture
def max_quality():
    def _set(value):
        config_manager.config.set_run_override("DOWNLOAD", "max_quality", value)
    yield _set
    config_manager.config.clear_run_override("DOWNLOAD", "max_quality")


def test_pages_hand_the_ceiling_and_the_steps_to_both_pickers(client, max_quality):
    max_quality(2160)
    page = client.get("/settings/").content.decode()
    assert page.count('data-max-quality="2160"') == 2  # quality.js and watchlist_picker.js
    assert page.count('data-quality-targets="2160p,1440p,1080p,720p,480p"') == 2


@pytest.mark.parametrize("script", ["quality.js", "watchlist_picker.js"])
def test_pickers_have_no_fixed_1080_cap(script):
    source = (STATIC / script).read_text(encoding="utf-8")
    assert not re.search(r"<=\s*1080\b", source)
    assert "config.maxQuality" in source and "config.qualityTargets" in source


def test_hint_shows_the_ceiling_and_stays_translated(max_quality):
    max_quality(1440)
    html = render_to_string("searchapp/quality_picker.html", {"max_quality": 1440})
    assert "Up to 1440p. Unavailable qualities can be monitored in Watchlist." in html
    catalog = json.loads((GUI_DIR / "searchapp" / "i18n" / "it.json").read_text(encoding="utf-8"))
    assert "Up to {height}p. Unavailable qualities can be monitored in Watchlist." in catalog
    assert "Choose a quality up to {height}p." in catalog


def test_watchlist_item_above_a_lowered_ceiling_says_so_and_does_not_download(client, max_quality, monkeypatch):
    started = []
    monkeypatch.setattr(watchlist_auto, "is_site_available", lambda alias: True)
    monkeypatch.setattr(watchlist_auto, "get_api", lambda alias: object())
    monkeypatch.setattr(views, "_run_download_in_thread", lambda *a, **k: started.append((a, k)))
    item = WatchlistItem.objects.create(
        name="Show", source_alias="site", item_payload=json.dumps({"name": "Show", "type": "tv"}),
        preferred_quality="2160p", auto_enabled=True,
    )
    max_quality(1080)
    watchlist_auto._process_item(item)
    item.refresh_from_db()
    assert item.auto_status == "2160p is above max_quality (1080p): raise it in config.toml or pick a lower quality"
    assert started == []
