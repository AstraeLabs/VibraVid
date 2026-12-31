# 11.12.26

import math
from datetime import datetime, timezone

from .tracks import VIDEO_ID, Source, Track

AUDIO_GROUP = "audio"
DEFAULT_BANDWIDTH = 5_000_000
INIT_NAME = "init.mp4"


def key_name(index: int) -> str:
    return f"key{index}.bin"


def master_playlist(source: Source) -> str:
    """One video only (several variants would let the player start from the wrong one) and its audio tracks, the first one as default."""
    video = source.track(VIDEO_ID)
    audios = [track for track in source.tracks.values() if track.kind == "audio"]
    bandwidth = (video.bandwidth or DEFAULT_BANDWIDTH) + max((track.bandwidth for track in audios), default=0)
    attributes = [f"BANDWIDTH={bandwidth}"]
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]

    names: set[str] = set()
    for position, track in enumerate(audios):
        lines.append("#EXT-X-MEDIA:" + ",".join(_audio_attributes(track, _unique_name(track, names), position == 0)))

    if video.width and video.height:
        attributes.append(f"RESOLUTION={video.width}x{video.height}")
    if audios:
        attributes.append(f'AUDIO="{AUDIO_GROUP}"')
    lines += ["#EXT-X-STREAM-INF:" + ",".join(attributes), f"{video.id}.m3u8"]
    return "\n".join(lines) + "\n"


def _unique_name(track: Track, taken: set[str]) -> str:
    """NAME of an audio track: players show it, and it has to be different for each one."""
    base = (track.name or track.language or "Audio").replace('"', "'").replace("\n", " ").strip() or "Audio"
    name, count = base, 2
    while name in taken:
        name, count = f"{base} {count}", count + 1
    taken.add(name)
    return name


def _audio_attributes(track: Track, name: str, default: bool) -> list[str]:
    attributes = ["TYPE=AUDIO", f'GROUP-ID="{AUDIO_GROUP}"', f'NAME="{name}"']
    if track.language:
        attributes.append(f'LANGUAGE="{track.language}"')
    if track.channels.split("/")[0].isdigit():
        attributes.append(f'CHANNELS="{track.channels}"')
    return [*attributes, f"DEFAULT={'YES' if default else 'NO'}", "AUTOSELECT=YES", f'URI="{track.id}.m3u8"']


def media_playlist(track: Track) -> str:
    """Every segment of a track (or the current sliding window for a live track)."""
    if track.is_live:
        first_seq, entries, is_ended = track.live_window()
        target = max(1, math.ceil(max((p.seconds for _, p in entries), default=2.0)))
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            f"#EXT-X-TARGETDURATION:{target}",
            f"#EXT-X-MEDIA-SEQUENCE:{first_seq}",
            "#EXT-X-INDEPENDENT-SEGMENTS",
        ]
        if track.init is not None:
            lines.append(f'#EXT-X-MAP:URI="{track.id}/{INIT_NAME}"')
        tmpl = track.live_template or {}
        if entries and "availability_start" in tmpl and "start" in tmpl and "duration" in tmpl:
            pdt_ts = float(tmpl["availability_start"]) + (first_seq - int(tmpl["start"])) * float(tmpl["duration"])
            pdt_iso = datetime.fromtimestamp(pdt_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{pdt_iso}")
        for seg_num, piece in entries:
            lines += [f"#EXTINF:{piece.seconds:.6f},", f"{track.id}/{seg_num}.{track.extension}"]
        if is_ended:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{max(1, math.ceil(max(piece.seconds for piece in track.pieces)))}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    key_indexes = {url: index for index, url in enumerate(track.keys)}
    current_key = None

    if track.init is not None:
        lines.append(f'#EXT-X-MAP:URI="{track.id}/{INIT_NAME}"')
    for index, piece in enumerate(track.pieces):
        if piece.discontinuity and index:
            lines.append("#EXT-X-DISCONTINUITY")
        if piece.key != current_key:
            current_key = piece.key
            lines.append(
                f'#EXT-X-KEY:METHOD=AES-128,URI="{track.id}/{key_name(key_indexes[piece.key[0]])}",IV=0x{piece.key[1]}'
                if piece.key else "#EXT-X-KEY:METHOD=NONE"
            )
        lines += [f"#EXTINF:{piece.seconds:.6f},", f"{track.id}/{index}.{track.extension}"]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"
