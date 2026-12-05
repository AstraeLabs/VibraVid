"""#793 in the GUI: anime search results grouped by show, seasons in TMDB numbering, downloads split per title."""

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "GUI"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webgui.settings")

import django
django.setup()

from searchapp.api import _anime_groups
from searchapp.api.animeunity import AnimeUnityAPI
from searchapp.views import _shared
from VibraVid.utils.media import anime_grouping, anime_id_map, anime_naming

_RECORDS = {
    37521: {"themoviedb_id": {"tv": 88803}, "season": {"tmdb": 1}, "episode_offset": None},  # Vinland Saga
    49387: {"themoviedb_id": {"tv": 88803}, "season": {"tmdb": 2}, "episode_offset": None},  # Vinland Saga 2
    39535: {"themoviedb_id": {"tv": 94664}, "season": {"tmdb": 1}, "episode_offset": None},  # Mushoku Tensei
    45576: {"themoviedb_id": {"tv": 94664}, "season": {"tmdb": 1}, "episode_offset": {"tmdb": 11}},  # ... Part 2
    18397: {"themoviedb_id": {"tv": 1429}, "season": {"tmdb": 0}, "episode_offset": None},  # Attack on Titan OVA
}
_EPISODES = {"1": 24, "2": 24, "3": 11, "4": 12, "5": 3}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(anime_id_map, "lookup", lambda mal_id=None, anilist_id=None: _RECORDS.get(int(mal_id)) if mal_id else None)
    monkeypatch.setattr(anime_grouping, "_ids_cache", {})
    monkeypatch.setattr(anime_grouping.disk_cache, "save", lambda *a: None)
    monkeypatch.setattr(AnimeUnityAPI, "_anime_fetch_ids", lambda self, item: (None, None))
    monkeypatch.setattr(AnimeUnityAPI, "_anime_episode_numbers", lambda self, member: list(range(1, _EPISODES[str(member.id)] + 1)))
    monkeypatch.setattr(AnimeUnityAPI, "search", lambda self, query: [])  # no new seasons published since the search
    _anime_groups._fresh_members.clear()
    anime_naming._identity_cache.clear()
    yield
    _anime_groups._fresh_members.clear()


def _raw(id_, name, mal_id=None, type_="tv", year="2019"):
    return {"id": id_, "name": name, "slug": name.lower().replace(" ", "-"), "type": type_, "url": f"https://au.example/anime/{id_}", "image": f"p{id_}.jpg", "year": year, "mal_id": mal_id, "anilist_id": None}


def _api():
    return AnimeUnityAPI()


def _search(api, *raws):
    return api.group_search_results([api._anime_member(raw) for raw in raws])


def test_search_merges_the_seasons_of_a_show_and_keeps_other_titles():
    api = _api()
    results = _search(
        api,
        _raw(1, "Vinland Saga", 37521),
        _raw(2, "Vinland Saga 2", 49387, year="2023"),
        _raw(9, "Vinland Saga Movie", type_="movie"),
        _raw(5, "Attack on Titan OVA", 18397),
    )
    assert [r.name for r in results] == ["Vinland Saga", "Vinland Saga Movie", "Attack on Titan OVA"]
    group = _anime_groups.group_of(results[0])
    assert results[0].tmdb_id == "88803" and results[0].year == "2019"
    assert [(m["name"], m["season"], m["offset"]) for m in group["members"]] == [("Vinland Saga", 1, 0), ("Vinland Saga 2", 2, 0)]
    json.dumps(results[0].__dict__)  # the result travels as a JSON payload
    assert _anime_groups.group_of(results[1]) is None


def test_group_seasons_use_tmdb_numbering_and_join_the_parts():
    api = _api()
    group = _search(api, _raw(3, "Mushoku Tensei", 39535), _raw(4, "Mushoku Tensei Part 2", 45576))[0]
    seasons = api.get_series_metadata(group)
    assert [(s.number, s.name) for s in seasons] == [(1, "Stagione 1")]
    assert [e.number for e in seasons[0].episodes] == list(range(1, 24))


def test_group_download_is_split_over_the_titles_in_their_own_numbering():
    api = _api()
    group = _search(api, _raw(3, "Mushoku Tensei", 39535), _raw(4, "Mushoku Tensei Part 2", 45576))[0]
    search_fn = mock.Mock()
    api._search_fn = search_fn
    assert api.start_download(group, season="1", episodes="10,11,12,13") is True
    calls = [(c.kwargs["direct_item"]["id"], c.kwargs["selections"]) for c in search_fn.call_args_list]
    assert calls == [(3, {"episode": "10,11", "season": "1"}), (4, {"episode": "1,2", "season": "1"})]
    assert all("series_folder" not in c.kwargs["direct_item"] for c in search_fn.call_args_list)


def test_a_title_unknown_to_the_crosswalk_downloads_into_the_shows_folder(monkeypatch):
    api = _api()
    monkeypatch.setattr(anime_naming, "canonical_identity", lambda **_: ("Vinland Saga", 2019))
    group = _search(api, _raw(1, "Vinland Saga", 37521), _raw(7, "Vinland Saga 3", 99999, year="2026"))[0]
    search_fn = mock.Mock()
    api._search_fn = search_fn
    api.start_download(group, season="3", episodes="*")
    (call,) = search_fn.call_args_list
    assert call.kwargs["direct_item"]["series_folder"] == ["Vinland Saga", 2019]
    assert call.kwargs["selections"] == {"episode": "*", "season": "3"}


def test_new_seasons_found_by_a_new_search_are_added(monkeypatch):
    api = _api()
    group = _search(api, _raw(1, "Vinland Saga", 37521))  # only season 1 when the result was saved
    assert _anime_groups.group_of(group[0]) is None  # a single title is not a group
    saved = _search(api, _raw(1, "Vinland Saga", 37521), _raw(2, "Vinland Saga 2", 49387))[0]
    saved.raw_data["anime_group"]["members"] = saved.raw_data["anime_group"]["members"][:1]
    monkeypatch.setattr(AnimeUnityAPI, "search", lambda self, query: [self._anime_member(_raw(1, "Vinland Saga", 37521)), self._anime_member(_raw(2, "Vinland Saga 2", 49387))])
    assert [s.number for s in api.get_series_metadata(saved)] == [1, 2]


@pytest.mark.parametrize(
    "mal_id, owned, expected",
    [
        (49387, {(2, 1), (2, 3), (1, 5)}, {(1, 1), (1, 3)}),  # "Vinland Saga 2" is S02 on disk
        (45576, {(1, 3), (1, 12), (1, 14)}, {(1, 1), (1, 3)}),  # a "Part 2" starts at E12 on disk
        (18397, {(0, 1)}, set()),  # specials are numbered when downloaded: nothing to match
    ],
)
def test_library_numbering_of_a_single_title_matches_the_gui(monkeypatch, mal_id, owned, expected):
    monkeypatch.setattr(anime_naming, "canonical_identity", lambda **_: ("Show", 2019))
    monkeypatch.setattr(anime_naming, "_format_has_year_token", lambda: False)
    api = _api()
    name, to_display = api.library_lookup(api._anime_member(_raw(2, "Show 2", mal_id)))
    assert name == "Show (2019)"
    assert to_display(frozenset(owned)) == frozenset(expected)


def test_global_search_groups_only_when_asked(monkeypatch):
    api = mock.Mock()
    api.search.return_value = []
    api.group_search_results.return_value = []
    monkeypatch.setattr(_shared, "get_api", lambda site: api)
    _shared._run_global_search("x", ["animeunity"])
    api.group_search_results.assert_not_called()
    _shared._run_global_search("x", ["animeunity"], group_anime=True)
    api.group_search_results.assert_called_once()
