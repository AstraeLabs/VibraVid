# 08.12.26

"""``_service``: what a service declares about itself (label, TMDB series matching, login, aliases), read without importing it."""

import glob
import logging
import os

import pytest

from VibraVid.services._base import site_loader, tmdb_artwork

SERVICES = {
    "alpha": '_service = {"label": "Alpha+", "tmdb_tv": True, "login": "required", "aliases": ["Alfa", " a1 "]}\n',
    "bravo": "",
    "charlie": '_service = {"label": "Charlie", "tmbd_tv": True, "login": "sometimes"}\n',
    "delta": "_service = dict(label=LABEL)\n",
}


class _NoDiskCache:
    """Keeps the real `.cache` manifest out of these tests (it prunes the entries of folders it did not see)."""

    @staticmethod
    def load(service, name):
        return {}

    @staticmethod
    def save(service, name, data, ttl=None):
        pass


@pytest.fixture
def services(tmp_path, monkeypatch):
    for indice, (name, extra) in enumerate(SERVICES.items()):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "__init__.py").write_text(f'indice = {indice}\n_useFor = "Serie"\n{extra}', encoding="utf-8")

    monkeypatch.setattr(site_loader, "__file__", str(tmp_path / "_base" / "site_loader.py"))
    monkeypatch.setattr(site_loader, "imp_sources", ["default"])
    monkeypatch.setattr(site_loader, "get_is_binary_installation", lambda: False)
    monkeypatch.setattr(site_loader, "disk_cache", _NoDiskCache)
    monkeypatch.setattr(site_loader, "hidden_services", lambda: {"bravo"})
    monkeypatch.setattr(site_loader, "_service_meta", {})
    monkeypatch.setattr(site_loader, "_services_scanned", False)
    return tmp_path


def test_declared_keys_are_read_and_aliases_normalised(services):
    assert site_loader.service_meta("ALPHA") == {"label": "Alpha+", "tmdb_tv": True, "login": "required", "aliases": ["alfa", "a1"]}


def test_service_meta_scans_the_sources_on_first_use(services):
    assert site_loader.service_meta("alpha")["label"] == "Alpha+"
    assert site_loader._services_scanned


def test_unknown_keys_and_invalid_values_are_dropped_with_a_warning(services, caplog):
    with caplog.at_level(logging.WARNING, logger=site_loader.logger.name):
        assert site_loader.service_meta("charlie") == {"label": "Charlie"}

    assert "unknown _service key 'tmbd_tv'" in caplog.text
    assert "invalid _service['login'] = 'sometimes'" in caplog.text


def test_a_non_literal_dict_is_ignored_with_a_warning(services, caplog):
    with caplog.at_level(logging.WARNING, logger=site_loader.logger.name):
        loaded = site_loader.load_search_functions()

    assert "delta_search" in loaded
    assert site_loader.service_meta("delta") == {}
    assert "Module 'delta': _service is not a plain literal dict" in caplog.text


def test_a_service_has_only_what_it_declares(services):
    assert site_loader.service_meta("bravo") == {}  # declares nothing (and is hidden)
    assert site_loader.service_meta("") == {}
    assert site_loader.service_meta("zulu") == {}


def test_aliases_and_names_include_hidden_services(services):
    assert site_loader.service_for_alias(" Alfa ") == "alpha"
    assert site_loader.service_for_alias("alpha") is None
    assert site_loader.service_names() == {"alpha", "bravo", "charlie", "delta"}


def test_tmdb_series_matching_follows_tmdb_tv(services):
    assert tmdb_artwork.tv_matching_allowed("alpha")
    assert not tmdb_artwork.tv_matching_allowed("bravo")
    assert not tmdb_artwork.tv_matching_allowed("charlie")
    assert not tmdb_artwork.tv_matching_allowed("")


def test_every_bundled_service_declares_a_valid_service_dict(caplog):
    services_dir = os.path.dirname(os.path.dirname(site_loader.__file__))
    with caplog.at_level(logging.WARNING, logger=site_loader.logger.name):
        for init_file in glob.glob(os.path.join(services_dir, "*", "__init__.py")):
            name = os.path.basename(os.path.dirname(init_file))
            if name.startswith("_"):
                continue
            site_loader._clean_service_meta(name, site_loader._read_service_dict(init_file))

    assert "_service" not in caplog.text


def test_listing_the_services_again_never_shows_them_empty(services, monkeypatch):
    """The GUI lists the services again while other threads read what they declare."""
    class _Watched(dict):
        def clear(self):
            raise AssertionError("emptied while another thread may be reading it")

    site_loader.load_search_functions()
    before = _Watched(site_loader._service_meta)
    monkeypatch.setattr(site_loader, "_service_meta", before)
    site_loader.load_search_functions()

    assert site_loader._service_meta is not before and site_loader._service_meta == before
    assert site_loader.service_meta("alpha")["tmdb_tv"] is True
