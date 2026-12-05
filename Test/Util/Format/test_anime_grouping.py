# 04.12.26

"""#793: one search result per anime show, with its seasons and parts, and selections spread over its titles."""

from unittest import mock

import pytest

from VibraVid.utils.media import anime_grouping, anime_id_map
from VibraVid.utils.media.anime_grouping import Candidate

# MAL id -> crosswalk record, as Fribb/anime-lists gives them
_RECORDS = {
    37521: {"themoviedb_id": {"tv": 88803}, "season": {"tmdb": 1}, "episode_offset": None},  # Vinland Saga
    49387: {"themoviedb_id": {"tv": 88803}, "season": {"tmdb": 2}, "episode_offset": None},  # Vinland Saga 2
    39535: {"themoviedb_id": {"tv": 94664}, "season": {"tmdb": 1}, "episode_offset": None},  # Mushoku Tensei
    45576: {"themoviedb_id": {"tv": 94664}, "season": {"tmdb": 1}, "episode_offset": {"tmdb": 11}},  # ... Part 2
    51179: {"themoviedb_id": {"tv": 94664}, "season": {"tmdb": 2}, "episode_offset": None},  # Mushoku Tensei 2
    18397: {"themoviedb_id": {"tv": 1429}, "season": {"tmdb": 0}, "episode_offset": None},  # Attack on Titan OVA
}


@pytest.fixture(autouse=True)
def _crosswalk():
    with mock.patch.object(anime_id_map, "lookup", side_effect=lambda mal_id=None, anilist_id=None: _RECORDS.get(int(mal_id)) if mal_id else None):
        yield


def _plan(*candidates):
    return anime_grouping.plan_groups([anime_grouping.place(c) for c in candidates])


@pytest.mark.parametrize(
    "name, title, season",
    [
        ("Vinland Saga 2 (ITA)", "Vinland Saga", 2),
        ("Mushoku Tensei: Jobless Reincarnation 2 Part 2", "Mushoku Tensei: Jobless Reincarnation", None),
        ("Overgeared Season 3", "Overgeared", 3),
        ("Re:Zero 2nd Season", "Re:Zero", 2),
        ("Naruto (2002)", "Naruto", None),
        ("Mob Psycho 100", "Mob Psycho 100", None),  # three digits are part of the name
        ("86", "86", None),
    ],
)
def test_display_title_and_title_season(name, title, season):
    assert anime_grouping.display_title(name) == title
    assert anime_grouping.title_season(name) == season


def test_seasons_and_parts_of_one_show_form_one_group_in_season_order():
    groups = _plan(
        Candidate("mt2", "Mushoku Tensei 2", mal_id=51179),
        Candidate("vs1", "Vinland Saga", mal_id=37521),
        Candidate("mt1b", "Mushoku Tensei Part 2", mal_id=45576),
        Candidate("vs2", "Vinland Saga 2", mal_id=49387),
        Candidate("mt1", "Mushoku Tensei", mal_id=39535),
    )
    assert [[m.ref for m in g.members] for g in groups] == [["mt1", "mt1b", "mt2"], ["vs1", "vs2"]]
    assert [(m.season, m.offset) for m in groups[0].members] == [(1, 0), (1, 11), (2, 0)]
    assert groups[0].tmdb_tv == 94664


def test_films_and_specials_stay_on_their_own():
    groups = _plan(
        Candidate("vs1", "Vinland Saga", mal_id=37521),
        Candidate("film", "Vinland Saga Movie", movie=True),
        Candidate("ova", "Attack on Titan OVA", mal_id=18397),
        Candidate("vs2", "Vinland Saga 2", mal_id=49387),
    )
    assert [[m.ref for m in g.members] for g in groups] == [["vs1", "vs2"], ["film"], ["ova"]]


def test_dub_and_sub_are_separate_groups():
    groups = _plan(
        Candidate("sub1", "Vinland Saga", mal_id=37521),
        Candidate("dub1", "Vinland Saga (ITA)", mal_id=37521, dub=True),
        Candidate("sub2", "Vinland Saga 2", mal_id=49387),
        Candidate("dub2", "Vinland Saga 2 (ITA)", mal_id=49387, dub=True),
    )
    assert [[m.ref for m in g.members] for g in groups] == [["sub1", "sub2"], ["dub1", "dub2"]]


def test_a_season_missing_from_the_crosswalk_joins_its_show_by_name():
    groups = _plan(Candidate("vs1", "Vinland Saga", mal_id=37521), Candidate("vs3", "Vinland Saga 3", mal_id=99999))
    assert len(groups) == 1
    assert [(m.ref, m.season, m.resolved) for m in groups[0].members] == [("vs1", 1, True), ("vs3", 3, False)]


def test_unknown_titles_group_by_name_and_take_free_seasons():
    groups = _plan(Candidate("b", "New Show 2"), Candidate("a", "New Show"), Candidate("x", "Other Show"))
    assert [[(m.ref, m.season) for m in g.members] for g in groups] == [[("a", 1), ("b", 2)], [("x", 1)]]


def test_a_number_in_the_name_is_not_taken_for_a_season():
    groups = _plan(Candidate("s2", "Kaiju No. 8 Season 2"), Candidate("s1", "Kaiju No. 8"))
    assert [[(m.ref, m.season) for m in g.members] for g in groups] == [[("s1", 1), ("s2", 2)]]


@pytest.mark.parametrize(
    "selection, expected",
    [
        ("*", {0: "*", 1: "*"}),
        ("3", {0: "3"}),
        ("12", {1: "1"}),
        ("11,12,13", {0: "11", 1: "1,2"}),
        ("10-13", {0: "10,11", 1: "1,2"}),
        ("5-*", {0: "5-*", 1: "*"}),
        ("12-*", {1: "*"}),
        ("14-*", {1: "3-*"}),
        ("", {}),
    ],
)
def test_selection_of_a_season_is_split_over_its_parts(selection, expected):
    assert anime_grouping.split_selection(selection, [(1, 11), (0, 0)]) == expected


def test_ids_are_fetched_once_and_cached(monkeypatch):
    store = {}
    monkeypatch.setattr(anime_grouping, "_ids_cache", None)
    monkeypatch.setattr(anime_grouping.disk_cache, "load", lambda *a: dict(store))
    monkeypatch.setattr(anime_grouping.disk_cache, "save", lambda service, name, data: store.update(data))
    fetch = mock.Mock(side_effect=lambda item: {"a": ("1", None), "b": (None, None)}[item])
    assert anime_grouping.resolve_ids(["a", "b"], key_of=str, fetch=fetch) == {"a": ("1", None), "b": (None, None)}
    assert anime_grouping.resolve_ids(["a", "b"], key_of=str, fetch=fetch) == {"a": ("1", None), "b": (None, None)}
    assert fetch.call_count == 2 and set(store) == {"a", "b"}


def test_a_failed_detail_page_is_not_cached(monkeypatch):
    monkeypatch.setattr(anime_grouping, "_ids_cache", {})
    monkeypatch.setattr(anime_grouping.disk_cache, "save", lambda *a: None)
    fetch = mock.Mock(side_effect=OSError("down"))
    assert anime_grouping.resolve_ids(["a"], key_of=str, fetch=fetch) == {}
    assert anime_grouping.cached_ids("a") is None
