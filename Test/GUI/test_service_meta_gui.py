# 08.12.26
# ruff: noqa: E402

"""GUI side of ``_service``: provider names, aliases, and adapters of services that are in no imp_service source."""

import importlib
import os
import sys
from pathlib import Path

repo_root = Path(__file__).resolve().parents[2]
gui_dir = repo_root / "GUI"
for p in (str(repo_root), str(gui_dir)):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django

django.setup()

import pytest
from searchapp import api
from searchapp.templatetags import cinema_extras

REAL_IMPORT = importlib.import_module


def _reload_registry():
    api._INITIALIZED = False
    api._initialize_registry()


@pytest.fixture
def broken_raiplay_adapter(monkeypatch):
    """The raiplay adapter fails to import as if its service were missing; the registry is rebuilt clean afterwards."""

    def import_module(name, package=None):
        if name == ".raiplay" and package == api.__package__:
            raise ModuleNotFoundError("No module named 'VibraVid.services.raiplay'")
        return REAL_IMPORT(name, package)

    monkeypatch.setattr(importlib, "import_module", import_module)
    yield monkeypatch
    monkeypatch.undo()
    _reload_registry()


def test_provider_names_come_from_the_service_label():
    assert cinema_extras.provider("plutotv") == "Pluto TV"
    assert cinema_extras.provider("discoveryplus") == "Discovery+"
    assert cinema_extras.provider("RaiPlay") == "RaiPlay"


def test_provider_without_label_is_the_folder_name_capitalised(monkeypatch):
    monkeypatch.setattr(cinema_extras, "service_meta", lambda name: {})

    assert cinema_extras.provider("my_new-service") == "My New Service"
    assert cinema_extras.provider("") == ""


def test_aliases_of_a_service_point_to_it():
    assert api.normalize_site("Nove") == "aurora"
    assert api.normalize_site(" DMAX ") == "aurora"
    assert api.normalize_site("raiplay") == "raiplay"
    assert api.normalize_site("nowhere") == "nowhere"


def test_a_real_service_name_is_never_taken_by_an_alias(monkeypatch):
    monkeypatch.setattr(api, "service_names", lambda: {"raiplay", "aurora"})
    monkeypatch.setattr(api, "service_for_alias", lambda name: "aurora")

    assert api.normalize_site("raiplay") == "raiplay"
    assert api.normalize_site("nove") == "aurora"


def test_adapter_of_a_service_in_no_source_is_skipped_quietly(broken_raiplay_adapter):
    broken_raiplay_adapter.setattr(api, "service_names", lambda: {"streamingcommunity"})

    _reload_registry()

    assert not any(err.startswith("raiplay:") for err in api.get_load_errors())


def test_adapter_failing_for_an_installed_service_is_reported(broken_raiplay_adapter):
    broken_raiplay_adapter.setattr(api, "service_names", lambda: {"raiplay"})

    _reload_registry()

    assert any(err.startswith("raiplay: ModuleNotFoundError") for err in api.get_load_errors())
