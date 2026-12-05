# 05.12.26

from VibraVid.core.manifest.mpd import DashParser

# Amazon-style: the same Representation id is listed again in a second AdaptationSet of the Period.
_MPD = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT8S">
  <Period id="p0">
    <AdaptationSet contentType="audio" lang="en">
      <Representation id="audio_en=128000" bandwidth="128000" codecs="mp4a.40.2" audioSamplingRate="48000">
        <BaseURL>first.mp4</BaseURL>
        <SegmentList>
          <Initialization range="0-99"/>
          <SegmentURL mediaRange="100-199"/>
          <SegmentURL mediaRange="200-299"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" lang="en">
      <Representation id="audio_en=128000" bandwidth="128000" codecs="mp4a.40.2" audioSamplingRate="48000">
        <BaseURL>second.mp4</BaseURL>
        <SegmentList>
          <Initialization range="0-99"/>
          <SegmentURL mediaRange="100-199"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""


def _parse(monkeypatch=None):
    parser = DashParser("https://cdn.example/path/manifest.mpd", content=_MPD, quiet=True)
    assert parser.fetch_manifest()
    calls = []
    if monkeypatch is not None:
        original = parser._parse_representation

        def counting(rep, *args, **kwargs):
            calls.append(rep.get("id"))
            return original(rep, *args, **kwargs)

        monkeypatch.setattr(parser, "_parse_representation", counting)
    return parser.parse_streams(), calls


def test_duplicate_representation_keeps_the_first_one():
    streams, _ = _parse()
    audio = [s for s in streams if s.type == "audio"]
    assert len(audio) == 1
    assert audio[0].segments[-1].url.endswith("first.mp4")
    assert len(audio[0].segments) == 3  # init + 2 media


def test_duplicate_representation_is_not_parsed(monkeypatch):
    _, calls = _parse(monkeypatch)
    assert calls == ["audio_en=128000"]
