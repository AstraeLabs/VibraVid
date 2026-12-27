from VibraVid.core.manifest.m3u8 import HLSParser
from VibraVid.core.utils.selector import StreamSelector


_MASTER = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud-low",NAME="Italian",LANGUAGE="it",URI="low_it.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud-high",NAME="Italian",LANGUAGE="it",URI="high_it.m3u8"\n'
    '#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="aud-low"\n'
    "v720.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="aud-high"\n'
    "v1080.m3u8\n"
)


def _parse_master():
    p = HLSParser("https://cdn.example.com/master.m3u8", content=_MASTER)
    p._resolve_drm = lambda streams, master_drm: None
    return p.parse_streams()


def test_selector_prefers_audio_group_linked_to_best_video():
    streams = _parse_master()
    StreamSelector("best", "it", "false").apply(streams)
    selected_vid = [s for s in streams if s.type == "video" and s.selected]
    selected_aud = [s for s in streams if s.type == "audio" and s.selected]
    assert len(selected_vid) == 1 and selected_vid[0].height == 1080
    assert len(selected_aud) == 1 and getattr(selected_aud[0], "_hls_group_id", "") == "aud-high"


def test_selector_prefers_audio_group_linked_to_720p_video():
    streams = _parse_master()
    StreamSelector("720p", "it", "false").apply(streams)
    selected_vid = [s for s in streams if s.type == "video" and s.selected]
    selected_aud = [s for s in streams if s.type == "audio" and s.selected]
    assert len(selected_vid) == 1 and selected_vid[0].height == 720
    assert len(selected_aud) == 1 and getattr(selected_aud[0], "_hls_group_id", "") == "aud-low"


def test_shared_audio_uri_across_groups_deduplicated_and_linked():
    shared_master = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="grp-a",NAME="Italian",LANGUAGE="it",URI="shared_it.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="grp-b",NAME="Italian",LANGUAGE="it",URI="shared_it.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080,AUDIO="grp-b"\n'
        "v1080.m3u8\n"
    )
    p = HLSParser("https://cdn.example.com/master.m3u8", content=shared_master)
    p._resolve_drm = lambda streams, master_drm: None
    streams = p.parse_streams()
    audios = [s for s in streams if s.type == "audio"]
    assert len(audios) == 1
    assert getattr(audios[0], "_hls_group_ids", set()) == {"grp-a", "grp-b"}
