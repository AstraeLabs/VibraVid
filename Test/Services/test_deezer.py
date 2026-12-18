# 17.12.26

import io
import os

import pytest
from Crypto.Cipher import Blowfish

from VibraVid.services._base.site_loader import resolve_service_submodule

try:
    _client_mod = resolve_service_submodule("deezer", "client")
    _downloader_mod = resolve_service_submodule("deezer", "downloader")
    _scrapper_mod = resolve_service_submodule("deezer", "scrapper")
except Exception:
    pytest.skip("deezer external service not installed", allow_module_level=True)

_BF_IV = _client_mod._BF_IV
DeezerClient = _client_mod.DeezerClient
derive_blowfish_key = _client_mod.derive_blowfish_key
format_duration = _client_mod.format_duration
parse_deezer_ref = _client_mod.parse_deezer_ref
decrypt_stream_to_file = _downloader_mod.decrypt_stream_to_file
AlbumScraper = _scrapper_mod.AlbumScraper
PlaylistScraper = _scrapper_mod.PlaylistScraper
PodcastScraper = _scrapper_mod.PodcastScraper


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.deezer.com/track/67238732", ("track", "67238732")),
        ("https://www.deezer.com/it/album/6575789", ("album", "6575789")),
        ("https://deezer.com/en-US/playlist/908622995", ("playlist", "908622995")),
        ("https://www.deezer.com/it/podcast/2003152", ("podcast", "2003152")),
        ("https://www.deezer.com/en/artist/27", ("artist", "27")),
        ("deezer-track:67238732", ("track", "67238732")),
        ("deezer-album:6575789", ("album", "6575789")),
        ("deezer-playlist:908622995", ("playlist", "908622995")),
        ("deezer-podcast:2003152", ("podcast", "2003152")),
        ("deezer-artist:27", ("artist", "27")),
        ("not-a-deezer-url", None),
    ],
)
def test_parse_deezer_ref(raw, expected):
    assert parse_deezer_ref(raw) == expected


def test_format_duration():
    assert format_duration(0) == "—"
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"


def test_blowfish_stripe_stream_decryption_arbitrary_chunk_boundaries():
    track_id = "67238732"
    key = derive_blowfish_key(track_id)
    assert len(key) == 16

    plaintext = os.urandom(2048 * 7 + 513)
    encrypted = bytearray()
    for idx in range(7):
        blk = plaintext[idx * 2048 : (idx + 1) * 2048]
        if idx % 3 == 0:
            blk = Blowfish.new(key, Blowfish.MODE_CBC, _BF_IV).encrypt(blk)
        encrypted.extend(blk)
    encrypted.extend(plaintext[2048 * 7 :])

    raw_bytes = bytes(encrypted)
    awkward_chunks = [raw_bytes[i : i + 777] for i in range(0, len(raw_bytes), 777)]

    out = io.BytesIO()
    seen_bytes = 0

    def _cb(n: int) -> None:
        nonlocal seen_bytes
        seen_bytes += n

    written = decrypt_stream_to_file(awkward_chunks, out, track_id=track_id, encrypted=True, on_bytes=_cb)
    assert written == len(plaintext)
    assert seen_bytes == len(plaintext)
    assert out.getvalue() == plaintext


def test_album_playlist_and_podcast_scrapers():
    album_scraper = AlbumScraper("12345", client=None)
    album_scraper._process_data(
        {
            "title": "Test Double Album",
            "artist": {"name": "Test Artist"},
            "release_date": "2024-05-10",
            "label": "Test Label",
            "cover_xl": "https://example.com/cover.jpg",
            "genres": {"data": [{"name": "Electronic"}]},
        },
        [
            {"id": 101, "title": "Intro", "disk_number": 1, "track_position": 1, "duration": 180, "artist": {"name": "Test Artist"}},
            {"id": 201, "title": "Disc 2 Opener", "disk_number": 2, "track_position": 1, "duration": 240, "artist": {"name": "Feat Artist"}},
        ],
    )
    assert len(album_scraper.seasons_manager) == 2
    d2 = album_scraper.getEpisodeSeasons(2)
    assert d2[0]["total_discs"] == 2
    assert d2[0]["label"] == "Test Label"
    assert d2[0]["duration"] == "4:00" and d2[0]["duration_seconds"] == 240

    pl_scraper = PlaylistScraper("999", client=None)
    pl_scraper._process_data(
        {"title": "Chill Mix", "creator": {"name": "Curator"}, "creation_date": "2025-01-15 12:00:00"},
        [{"id": 501, "title": "Song A", "duration": 200, "artist": {"name": "Art A"}, "album": {"title": "Alb A"}}],
    )
    assert pl_scraper.getEpisodeSeasons(1)[0]["is_playlist"] is True

    pod_scraper = PodcastScraper("2003152", client=None)
    pod_scraper._process_data(
        {"title": "Tech Pod", "description": "All tech", "picture_xl": "https://example.com/pod.jpg"},
        [{"id": 7001, "title": "Ep 1", "duration": 1200, "release_date": "2026-12-01 08:00:00", "description": "Notes"}],
    )
    eps = pod_scraper.getEpisodeSeasons(1)
    assert len(eps) == 1
    assert eps[0]["is_podcast"] is True
    assert eps[0]["release_date"] == "2026-12-01"


def test_live_deezer_rest_search_and_album():
    c = DeezerClient(arl="")
    try:
        tracks = c.search_tracks("daft punk instant crush", limit=3)
        assert tracks, "Expected live Deezer track search results"
        alb_id = tracks[0]["album"]["id"]
        scraper = AlbumScraper(alb_id, client=c)
        scraper.fetch()
        assert len(scraper.seasons_manager) >= 1
        assert len(scraper.getEpisodeSeasons(1)) >= 1
        artist = c.get_artist(27)  # Daft Punk
        assert artist.get("name") == "Daft Punk"
        artist_albums = c.get_artist_albums(27, limit=10)
        assert len(artist_albums) >= 1
        isrc_hit = c.get_track_by_isrc("USQX91300108")
        assert isrc_hit and isrc_hit.get("id")
    finally:
        c.close()
