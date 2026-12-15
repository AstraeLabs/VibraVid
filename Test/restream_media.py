# 11.12.26

"""A small fake site for the restream tests: clips made by ffmpeg, served on 127.0.0.1 with Range support and a log of the requests."""

import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from VibraVid.setup import get_ffmpeg_path, get_ffprobe_path

SECONDS = 12
AES_KEY = bytes(range(16))
KID = "0123456789abcdef0123456789abcdef"
DRM_KEY = "00112233445566778899aabbccddeeff"  # the key of the CENC titles under /cenc
MEDIA_SEQUENCE = 5
VIDEO = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0"]
AUDIO = ["-c:a", "aac", "-b:a", "64k", "-ac", "2"]
_RANGE = re.compile(r"bytes=(\d+)-(\d*)")
_VERSION = re.compile(r"version n?(\d+)\.")
FMP4_SEEK_MAJOR = 8  # older ffmpeg drops every frame after a seek in fMP4 HLS (trac.ffmpeg.org/ticket/7359), even on its own playlists

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=160x90
low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=320x180
{video}
"""
MASTER_AUDIO = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Italiano",LANGUAGE="it",DEFAULT=YES,AUTOSELECT=YES,URI="ita/index.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",LANGUAGE="en",DEFAULT=NO,AUTOSELECT=YES,URI="eng/index.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="Italiano",LANGUAGE="it",FORCED=YES,URI="subs.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=320x180,AUDIO="a",SUBTITLES="s"
video/index.m3u8
"""
SUBS_PLAYLIST = f"#EXTM3U\n#EXT-X-TARGETDURATION:{SECONDS}\n#EXTINF:{SECONDS},\nsubs.vtt\n#EXT-X-ENDLIST\n"
SUBS = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nCiao\n\n00:00:05.000 --> 00:00:07.000\nMondo\n"
SINGLE_FILE_MPD = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT{SECONDS}S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
 <Period>
  <AdaptationSet mimeType="video/mp4" contentType="video"><Representation id="v" bandwidth="900000" width="320" height="180" codecs="avc1.64001f">
   <BaseURL>video.mp4</BaseURL><SegmentBase indexRange="0-1"><Initialization range="0-1"/></SegmentBase></Representation></AdaptationSet>
  <AdaptationSet mimeType="audio/mp4" contentType="audio" lang="it"><Representation id="a" bandwidth="64000" codecs="mp4a.40.2" audioSamplingRate="44100">
   <BaseURL>audio.mp4</BaseURL><SegmentBase indexRange="0-1"><Initialization range="0-1"/></SegmentBase></Representation></AdaptationSet>
 </Period>
</MPD>
"""
WIDEVINE_PSSH = "AAAAOHBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7QAAABgSEAAAAAAAAAAAAAAAAAAAAABI49yVmwY="
WIDEVINE_PROTECTION = f"""
   <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"><cenc:pssh>{WIDEVINE_PSSH}</cenc:pssh></ContentProtection>"""
CENC_MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="static" mediaPresentationDuration="PT{seconds}S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
 <Period>
  <AdaptationSet mimeType="video/mp4" contentType="video">
   <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc" cenc:default_KID="01234567-89ab-cdef-0123-456789abcdef"/>{protection}
   <Representation id="v" bandwidth="900000" width="320" height="180" codecs="avc1.64001f">
   <BaseURL>video.mp4</BaseURL><SegmentBase indexRange="0-1"><Initialization range="0-1"/></SegmentBase></Representation></AdaptationSet>
  <AdaptationSet mimeType="audio/mp4" contentType="audio" lang="it">
   <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc" cenc:default_KID="01234567-89ab-cdef-0123-456789abcdef"/>{protection}
   <Representation id="a" bandwidth="64000" codecs="mp4a.40.2" audioSamplingRate="44100">
   <BaseURL>audio.mp4</BaseURL><SegmentBase indexRange="0-1"><Initialization range="0-1"/></SegmentBase></Representation></AdaptationSet>
 </Period>
</MPD>
"""
PROTECTED_HLS = f"""#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,{WIDEVINE_PSSH}",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",KEYFORMATVERSIONS="1"
#EXTINF:4,
0.ts
#EXT-X-ENDLIST
"""


def ffmpeg(*args, cwd=None) -> subprocess.CompletedProcess:
    result = subprocess.run([get_ffmpeg_path(), "-hide_banner", "-y", *map(str, args)], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    return result


def _cenc_playlist(file: Path) -> str:
    """HLS of a fragmented MP4 encrypted with CENC: its init and fragments as byte ranges of the one file, Widevine key tag."""
    data = file.read_bytes()
    boxes, start, fragments = [], 0, []
    while start + 8 <= len(data):
        size = int.from_bytes(data[start:start + 4], "big")
        boxes.append((start, data[start + 4:start + 8], size))
        start += size
    init_size = next(offset for offset, kind, _size in boxes if kind == b"moof")
    for (offset, kind, size), (_next, next_kind, next_size) in zip(boxes, boxes[1:], strict=False):
        if kind == b"moof" and next_kind == b"mdat":
            fragments.append((offset, size + next_size))
    seconds = SECONDS / len(fragments)
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", f"#EXT-X-TARGETDURATION:{round(seconds)}", "#EXT-X-PLAYLIST-TYPE:VOD",
             f'#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,{WIDEVINE_PSSH}",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",KEYFORMATVERSIONS="1"',
             f'#EXT-X-MAP:URI="{file.name}",BYTERANGE="{init_size}@0"']
    for offset, size in fragments:
        lines += [f"#EXTINF:{seconds:.3f},", f"#EXT-X-BYTERANGE:{size}@{offset}", file.name]
    return "\n".join([*lines, "#EXT-X-ENDLIST", ""])


def ffmpeg_major() -> int:
    match = _VERSION.search(ffmpeg("-version").stdout)
    return int(match[1]) if match else 0


def ffprobe(*args) -> str:
    result = subprocess.run([get_ffprobe_path(), "-v", "error", *map(str, args)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip()


def build_site(root: Path) -> Path:
    """Every kind of title the tests need, under *root*."""
    source = root / "source.mkv"
    hls = ["-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod"]
    for name in ("ts", "aes", "fmp4/video", "fmp4/ita", "fmp4/eng", "single", "dash", "dashfile", "mp4", "drm", "cenc"):
        (root / name).mkdir(parents=True)

    ffmpeg("-f", "lavfi", "-i", f"testsrc=size=320x180:rate=25:duration={SECONDS}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={SECONDS}", "-f", "lavfi", "-i", f"sine=frequency=880:duration={SECONDS}",
           "-map", "0", "-map", "1", "-map", "2", *VIDEO, *AUDIO, source)

    muxed = ["-i", source, "-map", "0:v", "-map", "0:a:0", "-c", "copy"]
    ffmpeg(*muxed, *hls, "-hls_segment_filename", "%d.ts", "index.m3u8", cwd=root / "ts")
    (root / "ts" / "master.m3u8").write_text(MASTER.format(video="index.m3u8"), encoding="utf-8")

    # AES-128 with no IV in the playlist and a media sequence that does not start at 0: the IV is the sequence number
    (root / "aes" / "secret.key").write_bytes(AES_KEY)
    (root / "aes" / "keyinfo").write_text("secret.key\nsecret.key\n", encoding="utf-8", newline="\n")
    ffmpeg(*muxed, *hls, "-start_number", MEDIA_SEQUENCE, "-hls_key_info_file", "keyinfo", "-hls_segment_filename", "%d.ts", "index.m3u8", cwd=root / "aes")
    playlist = (root / "aes" / "index.m3u8").read_text(encoding="utf-8")
    (root / "aes" / "index.m3u8").write_text(re.sub(r",IV=0x[0-9a-fA-F]+", "", playlist), encoding="utf-8")

    fragments = [*hls, "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", "%d.m4s", "index.m3u8"]
    for folder, stream in (("video", "0:v"), ("ita", "0:a:0"), ("eng", "0:a:1")):
        ffmpeg("-i", source, "-map", stream, "-c", "copy", *fragments, cwd=root / "fmp4" / folder)
    (root / "fmp4" / "master.m3u8").write_text(MASTER_AUDIO, encoding="utf-8")
    (root / "fmp4" / "subs.m3u8").write_text(SUBS_PLAYLIST, encoding="utf-8")
    (root / "fmp4" / "subs.vtt").write_text(SUBS, encoding="utf-8")

    ffmpeg(*muxed, *hls, "-hls_segment_type", "fmp4", "-hls_flags", "single_file", "index.m3u8", cwd=root / "single")

    ffmpeg("-i", source, "-map", "0", "-c", "copy", "-metadata:s:a:0", "language=ita", "-metadata:s:a:1", "language=eng",
           "-f", "dash", "-seg_duration", "2", "-adaptation_sets", "id=0,streams=0 id=1,streams=1 id=2,streams=2", "index.mpd", cwd=root / "dash")

    for name, stream in (("video", "0:v"), ("audio", "0:a:0")):
        ffmpeg("-i", source, "-map", stream, "-c", "copy", "-movflags", "cmaf+global_sidx", "-frag_duration", "2000000", f"{name}.mp4", cwd=root / "dashfile")
    (root / "dashfile" / "index.mpd").write_text(SINGLE_FILE_MPD, encoding="utf-8")

    ffmpeg(*muxed, "-movflags", "+faststart", "film.mp4", cwd=root / "mp4")
    (root / "drm" / "index.m3u8").write_text(PROTECTED_HLS, encoding="utf-8")
    ffmpeg(*muxed, "-movflags", "+faststart", "-encryption_scheme", "cenc-aes-ctr", "-encryption_key", KID, "-encryption_kid", KID, "film.mp4", cwd=root / "drm")
    for name, stream in (("video", "0:v"), ("audio", "0:a:0")):
        ffmpeg("-i", source, "-map", stream, "-c", "copy", "-movflags", "cmaf+global_sidx", "-frag_duration", "2000000",
               "-encryption_scheme", "cenc-aes-ctr", "-encryption_key", DRM_KEY, "-encryption_kid", KID, f"{name}.mp4", cwd=root / "cenc")
    (root / "cenc" / "index.mpd").write_text(CENC_MPD.format(seconds=SECONDS, protection=""), encoding="utf-8")
    (root / "cenc" / "widevine.mpd").write_text(CENC_MPD.format(seconds=SECONDS, protection=WIDEVINE_PROTECTION), encoding="utf-8")
    (root / "cenc" / "index.m3u8").write_text(_cenc_playlist(root / "cenc" / "video.mp4"), encoding="utf-8", newline="\n")
    return root


class Site:
    """The files of ``build_site`` over HTTP. ``expired`` is a set of path prefixes answered with 403."""

    def __init__(self, root: Path):
        self.root = root
        self.requests: list[str] = []
        self.expired: set[str] = set()
        self._lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802 - http.server API
                site.answer(self)

            do_HEAD = do_GET

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._server.handle_error = lambda *args: None  # a player closing its connection early is normal
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def answer(self, request) -> None:
        path = request.path.split("?")[0]
        if path.startswith("/v/"):  # /v/<version>/...: the same files behind links that can expire
            path = "/" + path.split("/", 3)[3]
        with self._lock:
            self.requests.append(request.path)
        if any(request.path.startswith(prefix) for prefix in self.expired):
            return self._send(request, 403, b"")
        target = self.root / path.lstrip("/")
        if not target.is_file():
            return self._send(request, 404, b"")

        size = os.path.getsize(target)
        match = _RANGE.match(request.headers.get("Range") or "")
        start, end = (int(match[1]), min(int(match[2] or size - 1), size - 1)) if match else (0, size - 1)
        with open(target, "rb") as handle:
            handle.seek(start)
            body = handle.read(end - start + 1)
        self._send(request, 206 if match else 200, body, {"Content-Range": f"bytes {start}-{end}/{size}"} if match else {})

    @staticmethod
    def _send(request, status: int, body: bytes, headers: dict | None = None) -> None:
        request.send_response(status)
        request.send_header("Content-Length", str(len(body)))
        request.send_header("Accept-Ranges", "bytes")
        for name, value in (headers or {}).items():
            request.send_header(name, value)
        request.end_headers()
        if request.command != "HEAD":
            try:
                request.wfile.write(body)
            except OSError:
                pass

    def asked(self, text: str) -> list[str]:
        return [path for path in self.requests if text in path]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
