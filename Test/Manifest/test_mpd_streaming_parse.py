# 05.12.26

import xml.etree.ElementTree as ET

from VibraVid.core.manifest import mpd as mpd_module
from VibraVid.core.manifest._utils import escape_bare_ampersands
from VibraVid.core.manifest.mpd import DashParser

_MPD = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="static" mediaPresentationDuration="PT40S">
  <Period id="p0">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentDurations timescale="1000"><S d="4000"/><S d="4000"/><S d="2000"/></SegmentDurations>
      <SegmentTemplate timescale="1000" initialization="$RepresentationID$/init.mp4" media="$RepresentationID$/$Time$.m4s" startNumber="1">
        <SegmentTimeline>
          <S t="0" d="4000" r="2"/>
          <S d="2000"/>
          <S t="20000" d="5000" r="1"/>
          <S d="10000"/>
        </SegmentTimeline>
      </SegmentTemplate>
      <Representation id="v1" bandwidth="1000000" width="1280" height="720" codecs="avc1.64001f"/>
      <Representation id="v2" bandwidth="3000000" width="1920" height="1080" codecs="avc1.640028"/>
    </AdaptationSet>
    <AdaptationSet contentType="audio" lang="it">
      <Representation id="a1" bandwidth="128000" codecs="mp4a.40.2" audioSamplingRate="48000">
        <BaseURL>audio.mp4</BaseURL>
        <SegmentList>
          <Initialization range="0-99"/>
          <SegmentURL mediaRange="150-299"/>
          <SegmentURL mediaRange="300-449"/>
          <SegmentURL mediaRange="450-599"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="text" mimeType="text/vtt" lang="en">
      <Representation id="s1" bandwidth="1000">
        <SegmentList>
          <SegmentURL media="sub/1.vtt"/>
          <SegmentURL media="sub/2.vtt?x=1&amp;y=2" mediaRange="0-10"/>
          <SegmentURL mediaRange="11-20"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

_URL = "https://cdn.example/path/manifest.mpd?token=abc"


def _segments(streams):
    return [
        (s.type, s.id, [(x.url, x.number, x.seg_type, x.byte_range, x.size, round(x.duration, 6), x.period_idx, x.encrypted) for x in s.segments])
        for s in streams
    ]


def _parse_packed(content):
    parser = DashParser(_URL, content=content, quiet=True)
    assert parser.fetch_manifest()
    return parser, parser.parse_streams()


def _parse_from_elements(content):
    """The same parse reading every SegmentURL / S straight from a full ElementTree, as before the streaming parser."""
    parser = DashParser(_URL, content=content, quiet=True)
    assert parser.fetch_manifest()
    parser._root = ET.fromstring(escape_bare_ampersands(content))
    parser._segment_urls, parser._timelines = {}, {}
    parser._resolve_base_url()
    return parser.parse_streams()


def test_packed_entries_give_the_same_streams_as_the_full_tree():
    _, packed = _parse_packed(_MPD)
    assert _segments(packed) == _segments(_parse_from_elements(_MPD))


def test_timeline_and_segment_list_are_expanded():
    _, streams = _parse_packed(_MPD)
    by_id = {s.id: s for s in streams}

    v1_media = [x.url for x in by_id["v1"].segments if x.seg_type == "media"]
    times = [u.split("/")[-1].split(".")[0] for u in v1_media]
    assert times == ["0", "4000", "8000", "12000", "20000", "25000", "30000"]

    audio = by_id["a1"].segments
    assert [x.byte_range for x in audio] == ["0-149", "150-299", "300-449", "450-599"]  # init gap closed up to the first range
    assert sum(x.size for x in audio) == 600

    sub = by_id["s1"].segments
    assert sub[0].url.startswith("https://cdn.example/path/sub/1.vtt") and sub[0].byte_range == ""
    assert "sub/2.vtt?x=1&y=2" in sub[1].url and sub[1].byte_range == "0-10"
    assert sub[2].byte_range == "11-20"


def test_per_segment_elements_leave_the_tree():
    parser, _ = _parse_packed(_MPD)
    tags = {el.tag.split("}")[-1] for el in parser._root.iter()}
    assert "SegmentURL" not in tags and "S" not in tags
    # the elements around them stay, with their attributes
    assert parser._root.find(".//mpd:SegmentDurations", mpd_module._NS).get("timescale") == "1000"
    assert parser._root.find(".//mpd:SegmentList/mpd:Initialization", mpd_module._NS).get("range") == "0-99"


def test_manifest_larger_than_one_feed_chunk():
    entries = "".join(f'<SegmentURL mediaRange="{i * 1000}-{i * 1000 + 999}"/>' for i in range(60_000))
    content = (
        '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT1H">'
        '<Period><AdaptationSet contentType="audio" lang="en"><Representation id="a" bandwidth="1" codecs="mp4a.40.2">'
        f"<BaseURL>a.mp4</BaseURL><SegmentList>{entries}</SegmentList></Representation></AdaptationSet></Period></MPD>"
    )
    assert len(content) > 2 * mpd_module._XML_FEED_CHARS

    parser, packed = _parse_packed(content)
    assert parser._root.tag.endswith("MPD")
    assert len(packed[0].segments) == 60_000
    assert packed[0].segments[-1].byte_range == "59999000-59999999"
    assert _segments(packed) == _segments(_parse_from_elements(content))


def test_broken_xml_still_fails_the_fetch():
    parser = DashParser(_URL, content="<MPD><Period>", quiet=True)
    parser.mpd_url = "file:///does/not/exist.mpd"  # the injected content fails, then the fallback read fails too
    assert parser.fetch_manifest() is False
