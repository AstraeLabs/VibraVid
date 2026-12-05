# 05.12.26

import copy

import pytest

from VibraVid.core.manifest.mpd import DashParser
from VibraVid.core.manifest.stream import Segment, Stream

_URL = "https://cdn.example/path/manifest.mpd"

_SINGLE_PERIOD = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="{type}" mediaPresentationDuration="PT40S">
  <Period id="p0">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate timescale="1000" initialization="$RepresentationID$/init.mp4" media="$RepresentationID$/$Time$.m4s">
        <SegmentTimeline><S t="0" d="4000" r="9"/></SegmentTimeline>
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
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

# p0 is a 10 s spot that p2 repeats: parse_streams drops it as an ad (see the duplicate-source Period logic).
# "v" spans all three Periods; "a_spot" lives only in the spot; "a" only in the programme.
_MULTI_PERIOD = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT40S">
  <Period id="p0" duration="PT10S">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v" bandwidth="1000000" width="1280" height="720" codecs="avc1.64001f">
        <SegmentList><Initialization sourceURL="v/init.mp4"/><SegmentURL media="spot/1.m4s"/><SegmentURL media="spot/2.m4s"/></SegmentList>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" lang="de">
      <Representation id="a_spot" bandwidth="64000" codecs="mp4a.40.2">
        <SegmentList><SegmentURL media="spot/a1.m4s"/><SegmentURL media="spot/a2.m4s"/></SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
  <Period id="p1" duration="PT20S">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v" bandwidth="1000000" width="1280" height="720" codecs="avc1.64001f">
        <SegmentList><Initialization sourceURL="v/init.mp4"/><SegmentURL media="main/1.m4s"/><SegmentURL media="main/2.m4s"/></SegmentList>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" lang="it">
      <Representation id="a" bandwidth="128000" codecs="mp4a.40.2">
        <SegmentList><SegmentURL media="main/a1.m4s"/><SegmentURL media="main/a2.m4s"/></SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
  <Period id="p2" duration="PT10S">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v" bandwidth="1000000" width="1280" height="720" codecs="avc1.64001f">
        <SegmentList><Initialization sourceURL="v/init.mp4"/><SegmentURL media="spot/1.m4s"/><SegmentURL media="spot/2.m4s"/></SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""


def _parse(content, eager=False, monkeypatch=None):
    if eager:
        monkeypatch.setattr(Stream, "defer_segments", lambda self, build: None)
    parser = DashParser(_URL, content=content, quiet=True)
    assert parser.fetch_manifest()
    return parser.parse_streams()


def _summary(streams):
    return [(s.id, s.segment_count, s.compute_estimated_size(), s.estimated_size_exact) for s in streams]


def _segments(streams):
    return [
        (s.id, [(x.url, x.number, x.seg_type, x.byte_range, x.size, x.duration, x.period_idx, x.encrypted) for x in s.segments])
        for s in streams
    ]


@pytest.mark.parametrize("content", [_SINGLE_PERIOD.format(type="static"), _MULTI_PERIOD])
def test_deferred_streams_match_the_eager_parse(content, monkeypatch):
    deferred = _parse(content)
    summary = _summary(deferred)
    with monkeypatch.context() as m:
        eager = _parse(content, eager=True, monkeypatch=m)
    assert summary == _summary(eager)
    assert _segments(deferred) == _segments(eager)


def test_count_and_size_do_not_build_the_segments():
    streams = _parse(_SINGLE_PERIOD.format(type="static"))
    assert streams and all(s.segments_deferred for s in streams)

    by_id = {s.id: s for s in streams}
    assert by_id["v1"].segment_count == 11  # init + 10
    assert by_id["a1"].compute_estimated_size() == 450 and by_id["a1"].estimated_size_exact
    assert "segs=11" in str(by_id["v1"])
    assert all(s.segments_deferred for s in streams)

    assert len(by_id["v1"].segments) == 11
    assert not by_id["v1"].segments_deferred and by_id["a1"].segments_deferred


def test_live_manifest_keeps_its_segments():
    streams = _parse(_SINGLE_PERIOD.format(type="dynamic"))
    assert streams and not any(s.segments_deferred for s in streams)


def test_multi_period_merge_and_ad_period_drop():
    by_id = {s.id: s for s in _parse(_MULTI_PERIOD)}
    assert set(by_id) == {"v", "a"}  # a_spot only had segments in the ad Period
    assert [x.url.split("/path/")[-1] for x in by_id["v"].segments if x.seg_type == "media"] == ["main/1.m4s", "main/2.m4s"]
    assert by_id["a"].segments_deferred and {x.period_idx for x in by_id["a"].segments} == {1}


def test_copy_and_assignment():
    s = Stream(type="audio", id="x")
    s.add_segment(Segment("https://cdn.example/1.m4s", 1, "media"))
    built = []

    def build():
        built.append(1)
        return [Segment("https://cdn.example/1.m4s", 1, "media")]

    s.defer_segments(build)
    assert s.segments_deferred and s.segment_count == 1 and not built

    clone = copy.copy(s)  # a copy carries the list, never the builder
    assert built == [1] and not clone.segments_deferred and clone.segments is s.segments

    s.defer_segments(build)
    s.segments = []  # an assignment replaces a pending builder
    assert not s.segments_deferred and s.segments == [] and built == [1]
