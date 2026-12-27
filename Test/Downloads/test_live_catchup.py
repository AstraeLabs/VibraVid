import pytest

from VibraVid.core.velora.util._catchup import filter_hls_catchup_segments, parse_catchup_range
from VibraVid.core.velora.util._hls import parse_hls_variant_playlist


def test_parse_catchup_range_formats():
    s, e = parse_catchup_range("-30m", now=1700001800.0)
    assert s == 1700000000.0 and e is None

    s, e = parse_catchup_range("1700000000-1700001800")
    assert (s, e) == (1700000000.0, 1700001800.0)

    s, e = parse_catchup_range("2026-12-27T15:00:00Z-2026-12-27T15:30:00Z")
    assert s is not None and e is not None and (e - s) == 1800.0

    with pytest.raises(ValueError):
        parse_catchup_range("1700001800-1700000000")


def test_hls_program_date_time_and_catchup_filter():
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:10\n"
        "#EXT-X-MEDIA-SEQUENCE:100\n"
        "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T15:00:00Z\n"
        "#EXTINF:10.0,\nseg0.ts\n"
        "#EXTINF:10.0,\nseg1.ts\n"
        "#EXTINF:10.0,\nseg2.ts\n"
        "#EXTINF:10.0,\nseg3.ts\n"
    )
    segs, _ = parse_hls_variant_playlist(playlist, "https://live.example.com/p.m3u8")
    assert len(segs) == 4
    assert segs[0]["program_date_time"] is not None
    assert segs[2]["program_date_time"] - segs[0]["program_date_time"] == 20.0

    start_ts, end_ts = parse_catchup_range("2026-12-27T15:00:10Z-2026-12-27T15:00:30Z")
    kept, reached_end = filter_hls_catchup_segments(segs, start_ts=start_ts, end_ts=end_ts)
    assert [s["url"].rsplit("/", 1)[-1] for s in kept] == ["seg1.ts", "seg2.ts"]
    assert reached_end is True

    all_kept, all_done = filter_hls_catchup_segments(segs, live_from_start=True)
    assert len(all_kept) == 4 and all_done is False
