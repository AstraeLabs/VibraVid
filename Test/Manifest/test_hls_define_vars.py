from VibraVid.core.manifest._hls_vars import parse_hls_defines, substitute_hls_vars
from VibraVid.core.manifest.m3u8 import HLSParser
from VibraVid.core.velora.util._hls import parse_hls_variant_playlist


def test_parse_hls_defines_name_import_and_queryparam():
    playlist = (
        "#EXTM3U\n"
        '#EXT-X-DEFINE:NAME="cdn",VALUE="https://cdn.example.com/live"\n'
        '#EXT-X-DEFINE:IMPORT="token"\n'
        '#EXT-X-DEFINE:QUERYPARAM="sig"\n'
    )
    vars_map = parse_hls_defines(
        playlist,
        playlist_url="https://edge.example.com/p.m3u8?sig=abc123&other=1",
        master_vars={"token": "tok999"},
    )
    assert vars_map == {
        "cdn": "https://cdn.example.com/live",
        "token": "tok999",
        "sig": "abc123",
    }
    assert (
        substitute_hls_vars("{$cdn}/seg.ts?t={$token}&s={$sig}&u={$unknown}", vars_map)
        == "https://cdn.example.com/live/seg.ts?t=tok999&s=abc123&u={$unknown}"
    )


def test_hls_master_and_variant_variable_substitution():
    master = (
        "#EXTM3U\n"
        '#EXT-X-DEFINE:NAME="base",VALUE="https://media.example.com/v1"\n'
        '#EXT-X-DEFINE:NAME="tok",VALUE="secret42"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Italian",LANGUAGE="it",URI="{$base}/aud.m3u8?t={$tok}"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080,AUDIO="aud"\n'
        "{$base}/vid.m3u8?t={$tok}\n"
    )
    parser = HLSParser("https://origin.example.com/master.m3u8", content=master)
    parser._resolve_drm = lambda streams, master_drm: None
    streams = parser.parse_streams()

    vid = next(s for s in streams if s.type == "video")
    aud = next(s for s in streams if s.type == "audio")
    assert vid.playlist_url == "https://media.example.com/v1/vid.m3u8?t=secret42"
    assert aud.playlist_url == "https://media.example.com/v1/aud.m3u8?t=secret42"
    assert getattr(vid, "_hls_vars", {}).get("tok") == "secret42"

    variant = (
        "#EXTM3U\n"
        '#EXT-X-DEFINE:IMPORT="tok"\n'
        '#EXT-X-DEFINE:NAME="path",VALUE="chunks"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="key.bin?t={$tok}"\n'
        '#EXT-X-MAP:URI="{$path}/init.mp4?t={$tok}"\n'
        "#EXTINF:6.0,\n"
        "{$path}/seg0.m4s?t={$tok}\n"
        "#EXT-X-ENDLIST\n"
    )
    segs, init_url = parse_hls_variant_playlist(
        variant,
        "https://media.example.com/v1/vid.m3u8",
        master_vars=getattr(vid, "_hls_vars", None),
    )
    assert init_url == "https://media.example.com/v1/chunks/init.mp4?t=secret42"
    assert len(segs) == 1
    assert segs[0]["url"] == "https://media.example.com/v1/chunks/seg0.m4s?t=secret42"
    assert segs[0]["enc"]["key_url"] == "https://media.example.com/v1/key.bin?t=secret42"
