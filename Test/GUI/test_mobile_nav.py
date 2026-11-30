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
from django.test import Client

STATIC = GUI_DIR / "searchapp" / "static" / "searchapp"


@pytest.fixture(scope="module")
def page():
    call_command("migrate", verbosity=0)
    return Client(HTTP_HOST="localhost").get("/settings/").content.decode()


def _media_block(css: str, width: int) -> str:
    match = re.search(r"@media \(max-width: %dpx\) \{(.*?)\n\}" % width, css, re.S)
    assert match, f"no @media (max-width: {width}px) block"
    return match.group(1)


def test_burger_opens_the_one_nav(page):
    assert page.count('id="cn-burger"') == 1
    assert 'aria-controls="cn-menu"' in page and 'aria-expanded="false"' in page
    assert re.search(r'<nav class="cn-menu"[^>]*\bid="cn-menu"', page)
    assert page.count('class="cn-menu"') == 1  # one link list for desktop and phones


def test_escape_gives_focus_back_to_the_burger(page):
    script = page[page.index('getElementById("cn-burger")'):]
    script = script[:script.index("</script>")]
    escape = script[script.index('"Escape"'):script.index('"resize"')]
    assert "burger.focus()" in escape


def test_burger_shows_below_900px_only():
    css = (STATIC / "cinema.css").read_text(encoding="utf-8")
    assert re.search(r"\.cn-burger \{[^}]*display: none;", css)
    assert ".cn .cn-burger { display: inline-flex;" in _media_block(css, 900)


def test_version_tag_makes_room_for_logout_on_phones():
    css = (STATIC / "cinema.css").read_text(encoding="utf-8")
    assert ".cn .cn-vtag { display: none; }" in _media_block(css, 480)


def test_burger_label_is_translated():
    catalog = json.loads((GUI_DIR / "searchapp" / "i18n" / "it.json").read_text(encoding="utf-8"))
    assert catalog.get("Sections")
