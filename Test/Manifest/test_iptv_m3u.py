from VibraVid.core.manifest.iptv_m3u import (
    expand_iptv_catchup_url,
    is_iptv_m3u,
    parse_iptv_m3u,
    select_iptv_channel,
)

_IPTV = (
    "#EXTM3U\n"
    '#EXTINF:-1 tvg-id="rai1.it" tvg-name="Rai 1" group-title="Italia" catchup="append" catchup-source="?start=${start}&end=${end}",Rai 1 HD\n'
    "#EXTVLCOPT:http-user-agent=VLC/3.0\n"
    "#EXTVLCOPT:http-referrer=https://tv.example.com/\n"
    "https://live.example.com/rai1/index.m3u8\n"
    '#EXTINF:-1 tvg-id="canale5.it" group-title="Italia",Canale 5\n'
    "channels/c5.m3u8\n"
)

_HLS_MEDIA = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:6\n"
    "#EXTINF:6.0,\n"
    "seg0.ts\n"
)


def test_is_iptv_m3u_distinguishes_hls():
    assert is_iptv_m3u(_IPTV) is True
    assert is_iptv_m3u(_HLS_MEDIA) is False


def test_parse_and_select_iptv_channels():
    channels = parse_iptv_m3u(_IPTV, base_url="https://iptv.example.com/list.m3u")
    assert len(channels) == 2
    assert channels[0].name == "Rai 1 HD"
    assert channels[0].group == "Italia"
    assert channels[0].headers == {"User-Agent": "VLC/3.0", "Referer": "https://tv.example.com/"}
    assert channels[1].url == "https://iptv.example.com/channels/c5.m3u8"

    assert select_iptv_channel(channels, "2") is channels[1]
    assert select_iptv_channel(channels, "rai1.it") is channels[0]
    assert select_iptv_channel(channels, "canale") is channels[1]


def test_expand_iptv_catchup_url():
    channels = parse_iptv_m3u(_IPTV)
    cu = expand_iptv_catchup_url(channels[0], 1700000000, 1700001800)
    assert cu == "https://live.example.com/rai1/index.m3u8?start=1700000000&end=1700001800"
