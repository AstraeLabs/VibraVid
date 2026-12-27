from unittest.mock import patch

from VibraVid.core.muxing.merge import _maybe_tag_hevc_video


def _run(tmp_path, out_path: str, streams: list[dict], copied: bool = True) -> list[str]:
    src = tmp_path / "in.mp4"
    src.write_bytes(b"")
    cmd: list[str] = []
    with patch("VibraVid.core.muxing.merge.get_stream_codecs", return_value=streams):
        _maybe_tag_hevc_video(cmd, str(src), out_path, copied)
    return cmd


def test_mkv_hevc_dv_uses_hvc1(tmp_path):
    assert _run(tmp_path, "out.mkv", [{"codec_type": "video", "codec_name": "hevc", "codec_tag": "dvh1", "dv_profile": 5}]) == ["-tag:v", "hvc1"]


def test_mp4_plain_hevc_uses_hvc1(tmp_path):
    assert _run(tmp_path, "out.mp4", [{"codec_type": "video", "codec_name": "hevc", "codec_tag": "hev1", "dv_profile": None}]) == ["-tag:v", "hvc1"]


def test_mp4_dv_profile_8_uses_hvc1(tmp_path):
    assert _run(tmp_path, "out.mp4", [{"codec_type": "video", "codec_name": "hevc", "codec_tag": "dvh1", "dv_profile": 8}]) == ["-tag:v", "hvc1"]


def test_mp4_dv_profile_5_uses_dvh1(tmp_path):
    assert _run(tmp_path, "out.mp4", [{"codec_type": "video", "codec_name": "hevc", "codec_tag": "dvhe", "dv_profile": 5}]) == ["-tag:v", "dvh1"]


def test_not_copied_skips_tag(tmp_path):
    assert _run(tmp_path, "out.mp4", [{"codec_type": "video", "codec_name": "hevc", "codec_tag": "hev1", "dv_profile": None}], copied=False) == []
