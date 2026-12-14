import json
from contextlib import contextmanager
import re
from curl_cffi.requests.exceptions import HTTPError
import pytest
from VibraVid.services import la7
from VibraVid.services.la7 import scrapper


# --- GraphQL mock infrastructure (JSON payloads instead of HTML pages) ---


class _MockGQLResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


class _MockGQLSession:
    """Mimics curl_cffi Session.get for GraphQL endpoints."""

    def __init__(self, hash_payloads=None):
        self.hash_payloads = dict(hash_payloads or {})
        self.requested_urls = []

    def get(self, url, **kwargs):
        self.requested_urls.append(url)
        m = re.search(r"/api/gql(?:-search)?/([a-f0-9]+)", url)
        if m and m.group(1) in self.hash_payloads:
            return _MockGQLResponse({"data": self.hash_payloads[m.group(1)]})
        return _MockGQLResponse({"data": {}})


def _mock_gql(monkeypatch, *hash_payload_pairs):
    """Patch scrapper.create_client; return the mock session.

    hash_payload_pairs: iterable of (hash, gql_data) where gql_data is the
    *data* dict (i.e. the value under the "data" key of a GraphQL response).
    """
    session = _MockGQLSession({h: p for h, p in hash_payload_pairs})

    @contextmanager
    def create_client(**kwargs):
        yield session

    monkeypatch.setattr(scrapper, "create_client", create_client)
    return session


def test_gql_errors_without_data_are_not_treated_as_empty_results(monkeypatch):
    class Response:
        def json(self):
            return {"errors": [{"message": "persisted query failed"}]}

        def raise_for_status(self):
            pass

    monkeypatch.setattr(
        scrapper,
        "get_with_retry",
        lambda *args, **kwargs: Response(),
    )

    with pytest.raises(RuntimeError, match="errors without data"):
        scrapper._gql_query(object(), "failed-query")


# --- Tests for get_programs ---


def test_program_search_uses_la7play_catalog_and_keeps_exact_title(monkeypatch):
    session = _mock_gql(
        monkeypatch,
        (
            scrapper.GQL_SEARCH,
            {
                "siteSearch": {
                    "groups": [
                        {
                            "contentType": "property",
                            "hits": [
                                {
                                    "contentType": "property",
                                    "title": "P2, l'ombra sulle stragi",
                                    "url": "/p2-lombra-sulle-stragi",
                                },
                                {
                                    "contentType": "property",
                                    "title": "Atlantide",
                                    "url": "/atlantide",
                                },
                            ],
                        }
                    ]
                }
            },
        ),
    )

    assert scrapper.get_programs("p2 l'ombra sulle stragi") == [
        ("P2, l'ombra sulle stragi", "/p2-lombra-sulle-stragi")
    ]
    assert len(session.requested_urls) == 1
    assert session.requested_urls[0].startswith(
        "https://www.la7play.it/api/gql-search/4da1e384f8a63808/"
    )


# --- Tests for program entries (compat layer) ---


def test_program_entries_keep_catalog_title_and_existing_download_route(monkeypatch):
    monkeypatch.setattr(
        la7,
        "get_programs",
        lambda query: [("P2, l'ombra sulle stragi", "/p2-lombra-sulle-stragi")],
    )

    entries = la7._search_programs("p2 l'ombra sulle stragi")

    assert len(entries) == 1
    assert entries[0].name == "P2, l'ombra sulle stragi"
    assert entries[0].url == "https://www.la7.it/p2-lombra-sulle-stragi/video"


# --- GetSerieInfo category tests ---


def test_getserieinfo_preserves_program_video_category_labels(monkeypatch):
    program_page = """
        <h1>Otto e mezzo</h1>
        <a href="/otto-e-mezzo/puntate">Puntate</a>
        <a href="/otto-e-mezzo/video/il-punto-di-paolo-pagliaro">
            Il Punto di Paolo Pagliaro
        </a>
    """
    video_category_page = """
        <a href="/otto-e-mezzo/video/il-punto-di-paolo-pagliaro/episodio-123">
            <img alt="Il Punto di Paolo Pagliaro - 14 dicembre">
        </a>
    """

    class Response:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    class Client:
        def get(self, url, timeout):
            if url == "https://www.la7.it/otto-e-mezzo":
                return Response(program_page)
            return Response(video_category_page)

    @contextmanager
    def create_client(**kwargs):
        yield Client()

    monkeypatch.setattr(scrapper, "create_client", create_client)
    info = scrapper.GetSerieInfo("/otto-e-mezzo/video")
    info.collect_info_title()
    assert info.series_name == "Otto e mezzo"
    assert [
        (season.name, season.slug) for season in info.seasons_manager.seasons
    ] == [
        ("Puntate", "https://www.la7.it/otto-e-mezzo/puntate"),
        (
            "Il Punto di Paolo Pagliaro",
            "https://www.la7.it/otto-e-mezzo/video/il-punto-di-paolo-pagliaro",
        ),
    ]

    episodes = info.getEpisodeSeasons(2)
    assert len(episodes) == 1
    assert episodes[0].name == "Il Punto di Paolo Pagliaro - 14 dicembre"
    assert episodes[0].url == (
        "https://www.la7.it/otto-e-mezzo/video/"
        "il-punto-di-paolo-pagliaro/episodio-123"
    )


def test_getserieinfo_retry_does_not_duplicate_partially_loaded_episodes():
    info = scrapper.GetSerieInfo("otto-e-mezzo")
    season = info.seasons_manager.add(
        scrapper.Season(
            number=1,
            name="Puntate",
            type="Category",
            slug="https://www.la7.it/otto-e-mezzo/puntate",
        )
    )
    page_two_attempts = 0

    def fetch_page(client, section_url, page_number):
        nonlocal page_two_attempts
        if page_number == 1:
            return "page one"
        page_two_attempts += 1
        if page_two_attempts == 1:
            raise HTTPError("temporary error")
        return "page two"

    info._fetch_page = fetch_page
    info._extract_episodes = (
        lambda html, section: [
            (
                "Episode 1" if html == "page one" else "Episode 2",
                f"https://www.la7.it/otto-e-mezzo/puntate/episode-{1 if html == 'page one' else 2}",
            )
        ]
    )
    info._has_next_page = lambda html, section, page: page == 1

    assert [episode.name for episode in info.getEpisodeSeasons(1)] == ["Episode 1"]
    assert [
        episode.name for episode in info.getEpisodeSeasons(1)
    ] == ["Episode 1", "Episode 2"]
    assert season.episodes.episodes[0].url.endswith("/episode-1")


def test_getserieinfo_loads_all_pages_until_no_next(monkeypatch, capsys):
    @contextmanager
    def create_client(**kwargs):
        yield object()

    monkeypatch.setattr(scrapper, "create_client", create_client)
    info = scrapper.GetSerieInfo("long-program")
    info.seasons_manager.add(
        scrapper.Season(
            number=1,
            name="Puntate",
            type="Category",
            slug="https://www.la7.it/long-program/puntate",
        )
    )
    requested_pages = []

    def fetch_page(client, section, page):
        requested_pages.append(page)
        return str(page)

    info._fetch_page = fetch_page
    info._extract_episodes = lambda html, section: [
        (f"Episode {html}", f"https://www.la7.it/long-program/puntate/{html}")
    ]
    info._has_next_page = lambda html, section, page: page < 1000

    episodes = info.getEpisodeSeasons(1)

    assert len(episodes) == 1000
    assert requested_pages == list(range(1, 1001))
    assert episodes[0].name == "Episode 1"
    assert episodes[-1].name == "Episode 1000"
    warning = " ".join(capsys.readouterr().out.split())
    assert "remaining episodes were not loaded" not in warning


# --- Tests for get_films ---


def test_film_search_uses_la7play_catalog(monkeypatch):
    search_data = {
        "siteSearch": {
            "totalPages": 1,
            "groups": [
                {
                    "contentType": "film",
                    "hits": [
                        {
                            "id": "entity:node/400880:it",
                            "title": "Un colpo perfetto",
                            "url": "/film/un-colpo-perfetto-400880",
                            "contentType": "film",
                        }
                    ],
                }
            ],
        }
    }
    session = _mock_gql(
        monkeypatch,
        (
            scrapper.GQL_SEARCH,
            search_data,
        ),
    )

    assert scrapper.get_films("colpo perfetto") == [
        ("Un colpo perfetto", "https://www.la7play.it/film/un-colpo-perfetto-400880")
    ]
    assert len(session.requested_urls) == 1
    assert session.requested_urls[0].startswith(
        "https://www.la7play.it/api/gql-search/4da1e384f8a63808/"
    )


def test_film_search_only_requests_first_relevance_page(monkeypatch):
    session = _mock_gql(
        monkeypatch,
        (
            scrapper.GQL_SEARCH,
            {
                "siteSearch": {
                    "totalPages": 12,
                    "groups": [
                        {
                            "contentType": "film",
                            "hits": [
                                {
                                    "title": "Churchill",
                                    "url": "/film/churchill-400001",
                                    "contentType": "film",
                                }
                            ],
                        }
                    ],
                }
            },
        ),
    )

    assert scrapper.get_films("churchill") == [
        ("Churchill", "https://www.la7play.it/film/churchill-400001")
    ]
    assert len(session.requested_urls) == 1


def test_video_search_keeps_program_label_on_playable_video(monkeypatch):
    session = _mock_gql(
        monkeypatch,
        (
            scrapper.GQL_SEARCH,
            {
                "siteSearch": {
                    "totalPages": 5,
                    "groups": [
                        {
                            "contentType": "video",
                            "hits": [
                                {
                                    "title": "St. 1 Episodio 3",
                                    "propertyName": "La furia e il frastuono",
                                    "url": (
                                        "/la-furia-e-il-frastuono/episodi/"
                                        "st-1-episodio-3-396178"
                                    ),
                                    "contentType": "video",
                                }
                            ],
                        }
                    ],
                }
            },
        ),
    )

    assert scrapper.get_videos("furia frastuono") == [
        (
            "St. 1 Episodio 3 - La furia e il frastuono",
            "https://www.la7play.it/la-furia-e-il-frastuono/episodi/"
            "st-1-episodio-3-396178",
        )
    ]
    assert len(session.requested_urls) == 1


def test_video_search_skips_movie_metadata_lookup(monkeypatch):
    monkeypatch.setattr(
        la7,
        "get_videos",
        lambda query: [
            ("Clip - Otto e mezzo", "https://www.la7play.it/otto-e-mezzo/video/clip-1")
        ],
    )

    entries = la7._search_videos("otto")

    assert len(entries) == 1
    assert entries[0].year == ""


def test_film_search_catches_gql_error_and_returns_empty(monkeypatch):
    def get_with_retry(client, url, **kwargs):
        raise HTTPError("HTTP 503")

    monkeypatch.setattr(scrapper, "get_with_retry", get_with_retry)

    assert scrapper.get_films("colpo perfetto") == []


# --- Tests for get_documentaries ---


def test_documentary_search_ignores_non_documentari_evento_singolo(monkeypatch):
    content_slots_data = {
        "route": {
            "entity": {
                "contentSlots": [
                    {
                        "__typename": "NodeContentCarousel",
                        "paginatedItems": {
                            "items": [
                                {
                                    "__typename": "NodeEventoSingolo",
                                    "title": "Fuori dai documentari",
                                    "path": "/video/qualcosa-400999",
                                }
                            ]
                        },
                    }
                ]
            }
        }
    }
    session = _mock_gql(
        monkeypatch,
        (
            scrapper.GQL_CONTENT_SLOTS,
            content_slots_data,
        ),
    )

    assert scrapper.get_documentaries("qualcosa") == []
    assert len(session.requested_urls) == 1


def test_documentary_episode_search_groups_by_series(monkeypatch):
    content_slots_data = {
        "route": {
            "entity": {
                "contentSlots": [
                    {
                        "__typename": "NodeContentCarousel",
                        "paginatedItems": {
                            "items": [
                                {
                                    "__typename": "NodeReplica",
                                    "title": "St. 1 Episodio 1 - Le strade che hanno cambiato il mondo",
                                    "path": "/lingegneria-del-passato/puntate/st-1-episodio-1-398753",
                                    "property": {"titolo": "L'ingegneria del passato"},
                                },
                                {
                                    "__typename": "NodeReplica",
                                    "title": "St. 1 Episodio 2 - Una nuova strada",
                                    "path": "/lingegneria-del-passato/puntate/st-1-episodio-2-398754",
                                    "property": {"titolo": "L'ingegneria del passato"},
                                },
                            ]
                        },
                    }
                ]
            }
        }
    }
    session = _mock_gql(
        monkeypatch,
        (
            scrapper.GQL_CONTENT_SLOTS,
            content_slots_data,
        ),
    )

    assert scrapper.get_documentaries("ingegneria") == [
        ("L'ingegneria del passato", "https://www.la7play.it/lingegneriadelpassato")
    ]
    # Deduplicated by compact slug: a single series result
    assert len(session.requested_urls) == 1


# --- Tests for documentary entries (compat layer) ---


def test_documentary_results_use_tv_download_entries(monkeypatch):
    url = "https://www.la7play.it/il-vangelo-della-ricchezza"
    monkeypatch.setattr(
        la7,
        "get_documentaries",
        lambda query: [("Il Vangelo della ricchezza", url)],
    )

    entries = la7._search_documentaries("vangelo ricchezza")

    assert len(entries) == 1
    assert entries[0].name == "Il Vangelo della ricchezza"
    assert entries[0].type == "tv"
    assert entries[0].path_id == "/il-vangelo-della-ricchezza"
    assert entries[0].url == "https://www.la7.it/il-vangelo-della-ricchezza/video"


def test_documentary_section_search_returns_program_entries(monkeypatch):
    monkeypatch.setattr(
        la7,
        "get_documentaries",
        lambda query: [
            (
                "Il Vangelo della ricchezza",
                "https://www.la7play.it/il-vangelo-della-ricchezza",
            )
        ],
    )
    entries = la7._search_documentaries("vangelo ricchezza")
    monkeypatch.setattr(la7, "_search_documentaries", lambda query: entries)
    monkeypatch.setattr(
        la7.entries_manager,
        "add",
        lambda entry: la7.entries_manager.media_list.append(entry),
    )

    assert la7.title_search("vangelo ricchezza", section="documentaries") == 1
    assert la7.entries_manager.get(0).name == "Il Vangelo della ricchezza"


def test_title_search_keeps_other_catalogs_when_films_are_unavailable(
    monkeypatch, capsys
):
    searched_catalogs = []
    monkeypatch.setattr(
        la7,
        "get_programs",
        lambda query: (
            searched_catalogs.append("programmi")
            or [("La furia e il frastuono", "/la-furia-e-il-frastuono")]
        ),
    )

    def unavailable_films(query):
        searched_catalogs.append("film")
        raise HTTPError("HTTP 503")

    monkeypatch.setattr(la7, "get_films", unavailable_films)
    monkeypatch.setattr(
        la7,
        "get_videos",
        lambda query: (
            searched_catalogs.append("video")
            or [
                (
                    "Churchill, gigante del XX secolo",
                    "https://www.la7play.it/documentari/churchill-395654",
                )
            ]
        ),
    )
    monkeypatch.setattr(
        la7.entries_manager,
        "add",
        lambda entry: la7.entries_manager.media_list.append(entry),
    )

    assert la7.title_search("vangelo ricchezza") == 2
    assert set(searched_catalogs) == {"programmi", "film", "video"}
    assert {entry.name for entry in la7.entries_manager.media_list} == {
        "La furia e il frastuono",
        "Churchill, gigante del XX secolo",
    }
    churchill = next(
        entry
        for entry in la7.entries_manager.media_list
        if entry.name == "Churchill, gigante del XX secolo"
    )
    assert churchill.type == "movie"
    assert "HTTP 503" not in capsys.readouterr().out


def test_title_search_hides_program_episodes_when_program_matches(monkeypatch):
    program = la7.Entries(
        name="Otto e mezzo",
        type="tv",
        url="https://www.la7.it/otto-e-mezzo/video",
        path_id="/otto-e-mezzo",
        year="9999",
    )
    episode = la7.Entries(
        name="Il Punto di Paolo Pagliaro - Otto e mezzo",
        type="movie",
        url=(
            "https://www.la7play.it/otto-e-mezzo/video/"
            "il-punto-di-paolo-pagliaro-episode-123"
        ),
        year="9999",
    )
    unrelated_video = la7.Entries(
        name="Otto mesi - L'aria che tira",
        type="movie",
        url="https://www.la7play.it/aria-che-tira/video/clip-1",
        year="",
    )
    monkeypatch.setattr(la7, "_search_programs", lambda query: [program])
    monkeypatch.setattr(la7, "_search_films", lambda query: [])
    monkeypatch.setattr(
        la7, "_search_videos", lambda query: [episode, unrelated_video]
    )

    assert la7.title_search("otto e mezzo") == 1
    assert la7.entries_manager.get(0).name == "Otto e mezzo"
    assert la7.entries_manager.get(0).type == "tv"


def test_title_search_keeps_video_when_no_program_matches(monkeypatch):
    video = la7.Entries(
        name="Otto e mezzo - ospite della puntata",
        type="movie",
        url="https://www.la7play.it/otto-e-mezzo/video/episodio-123",
        year="9999",
    )
    monkeypatch.setattr(la7, "_search_programs", lambda query: [])
    monkeypatch.setattr(la7, "_search_films", lambda query: [])
    monkeypatch.setattr(la7, "_search_videos", lambda query: [video])

    assert la7.title_search("otto e mezzo ospite") == 1
    assert la7.entries_manager.get(0).type == "movie"
