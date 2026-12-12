# 08.12.26

import pytest

from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services import youtube
from VibraVid.services._base import Entries, EntriesManager

VIDEO_ID = "dQw4w9WgXcQ"
PLAYLIST = {
    "uploader": "Channel X",
    "entries": [
        {"id": "zzzzzzzzzz1", "title": "Zebra"},
        {"id": "aaaaaaaaaa2", "title": "Alpha", "uploader": "Guest"},
        {"id": "mmmmmmmmmm3", "title": "Middle"},
    ],
}


@pytest.fixture
def yt(monkeypatch):
    calls = []

    def fake_extract_info(target, timeout=60, playlist_end=None, **_kwargs):
        calls.append((target, playlist_end))
        if target.startswith("ytsearch"):
            return {"entries": [{"id": "sssssssssss", "title": "Found", "uploader": "Someone"}]}
        if "watch?v=" in target:
            return {"id": target.rsplit("=", 1)[1], "title": "Never Gonna", "uploader": "Rick", "duration": 213}
        if "playlist?list=" in target or target.endswith(("/videos", "/shorts", "/streams")):
            return PLAYLIST
        return None

    monkeypatch.setattr(youtube.YTDLPDownloader, "extract_info", staticmethod(fake_extract_info))
    return calls


def _names() -> list[str]:
    return [entry.title for entry in youtube.entries_manager.media_list]


def test_text_is_a_search(yt):
    assert youtube.title_search("rick astley") == 1
    assert yt == [("ytsearch25:rick astley", None)]
    assert youtube.entries_manager.keep_order is False


@pytest.mark.parametrize(
    "link",
    [
        f"https://www.youtube.com/watch?v={VIDEO_ID}",
        f"https://youtu.be/{VIDEO_ID}?si=abc",
        f"youtu.be/{VIDEO_ID}",
        f"www.youtube.com/shorts/{VIDEO_ID}",
        f"https://m.youtube.com/watch?v={VIDEO_ID}&t=42",
        f"https://music.youtube.com/watch?v={VIDEO_ID}",
        f"https://www.youtube.com/watch?v={VIDEO_ID}&list=PLxyz",  # the video, not its playlist
    ],
)
def test_a_video_link_gives_that_video(yt, link):
    assert youtube.title_search(link) == 1
    assert yt == [(f"https://www.youtube.com/watch?v={VIDEO_ID}", None)]
    assert _names() == ["Never Gonna"]


@pytest.mark.parametrize(
    ("link", "listed"),
    [
        ("https://www.youtube.com/playlist?list=PLxyz", "https://www.youtube.com/playlist?list=PLxyz"),
        ("https://www.youtube.com/@channelx", "https://www.youtube.com/@channelx/videos"),
        ("https://www.youtube.com/@channelx/shorts", "https://www.youtube.com/@channelx/shorts"),
        ("youtube.com/channel/UC123/", "https://www.youtube.com/channel/UC123/videos"),
    ],
)
def test_a_playlist_or_channel_link_lists_its_videos_in_order(yt, link, listed):
    assert youtube.title_search(link) == 3
    assert yt == [(listed, youtube._LIST_LIMIT)]

    youtube.entries_manager.sort_by_fuzzy_score(link)  # what base_search does next: the order must survive
    assert _names() == ["Zebra", "Alpha", "Middle"]
    assert [e.artist for e in youtube.entries_manager.media_list] == ["Channel X", "Guest", "Channel X"]


@pytest.mark.parametrize("link", ["https://vimeo.com/123456", "https://example.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/feed/trending"])
def test_other_links_find_nothing(yt, link, printed):
    assert youtube.title_search(link) == 0
    assert yt == []
    assert youtube._resolve_url_to_item(link) is None
    assert "link" in printed()


def test_resolve_url_to_item_is_for_videos_only(yt):
    item = youtube._resolve_url_to_item(f"https://youtu.be/{VIDEO_ID}")
    assert item["id"] == VIDEO_ID and item["url"] == f"https://www.youtube.com/watch?v={VIDEO_ID}"
    assert youtube._resolve_url_to_item("https://www.youtube.com/playlist?list=PLxyz") is None  # the search lists it
    assert youtube._resolve_url_to_item("rick astley") is None


@pytest.fixture
def url_option():
    previous = context_tracker.site_options

    def _set(url):
        context_tracker.site_options = {"url": url}
    yield _set
    context_tracker.site_options = previous


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://youtu.be/{VIDEO_ID}", ("direct", VIDEO_ID)),
        ("https://www.youtube.com/playlist?list=PLxyz", ("search", "https://www.youtube.com/playlist?list=PLxyz")),
    ],
)
def test_url_option(yt, url_option, monkeypatch, url, expected):
    seen = []
    monkeypatch.setattr(youtube, "_search", lambda text, only_db, direct, *rest: seen.append(("direct", direct["id"]) if direct else ("search", text)) or True)
    url_option(url)
    assert youtube.search() is True
    assert seen == [expected]


def test_keep_order_is_reset_by_clear():
    manager = EntriesManager()
    manager.keep_order = True
    manager.clear()
    manager.media_list = [Entries(name="b"), Entries(name="a")]
    manager.sort_by_fuzzy_score("a")
    assert [e.name for e in manager.media_list] == ["a", "b"]
