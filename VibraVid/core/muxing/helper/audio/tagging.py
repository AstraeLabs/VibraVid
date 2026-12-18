# 16.04.24

import base64
import logging
from collections import OrderedDict
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    APIC,
    COMM,
    ID3,
    TALB,
    TBPM,
    TCON,
    TCOP,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TPUB,
    TRCK,
    TSRC,
    TXXX,
    USLT,
    ID3NoHeaderError,
)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus

from VibraVid.utils.http_client import fetch_image_bytes

logger = logging.getLogger(__name__)

_ARTIST_SEPARATORS = (", ", " feat. ", " ft. ", " featuring ", " & ", " x ", " / ")
_COVER_CACHE: OrderedDict[str, bytes] = OrderedDict()
_COVER_CACHE_MAX = 64


def _primary_artist(artist: str) -> str:
    """Reduce a possibly multi-artist string ("Drake, 21 Savage") to its first/main artist."""
    if not artist:
        return artist
    best = artist
    for sep in _ARTIST_SEPARATORS:
        head = artist.split(sep, 1)[0].strip()
        if len(head) < len(best):
            best = head
    return best or artist


def detect_image_mime(data: bytes) -> tuple[str, str]:
    """Return `(mime_type, file_ext)` inferred from image magic bytes."""
    if not data:
        return ("image/jpeg", ".jpg")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", ".png")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    return ("image/jpeg", ".jpg")


def _fetch_cover(url: str) -> bytes | None:
    """Download cover image bytes from a URL with an in-memory LRU cache (avoids re-downloading per album track)."""
    if not url:
        return None
    cached = _COVER_CACHE.get(url)
    if cached is not None:
        _COVER_CACHE.move_to_end(url)
        return cached
    data = fetch_image_bytes(url)
    if data:
        _COVER_CACHE[url] = data
        if len(_COVER_CACHE) > _COVER_CACHE_MAX:
            _COVER_CACHE.popitem(last=False)
    return data


def _format_replaygain(value: float | str | None) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        return f"{float(value):+.2f} dB"
    s = str(value).strip()
    if not s:
        return ""
    try:
        return f"{float(s):+.2f} dB"
    except ValueError:
        return s


def _effective_date(year: str, release_date: str) -> str:
    rd = str(release_date or "").strip()
    if rd:
        return rd[:10]
    return str(year or "").strip()


def _tag_flac(
    path: Path,
    title: str,
    artist: str,
    album: str,
    year: str,
    track_number: int | None,
    genre: str,
    cover_url: str | None,
    album_artist: str = "",
    lyrics: str | None = None,
    *,
    disc_number: int | None = None,
    total_discs: int | None = None,
    total_tracks: int | None = None,
    isrc: str = "",
    label: str = "",
    copyright_text: str = "",
    bpm: int | float | None = None,
    explicit: bool | None = None,
    replaygain_track_gain: float | str | None = None,
    comment: str = "",
    release_date: str = "",
    is_podcast: bool = False,
) -> None:
    """Write Vorbis comment tags + cover art to a FLAC file."""
    audio = FLAC(str(path))
    audio["title"] = [title]
    audio["artist"] = [artist]
    audio["albumartist"] = [album_artist or _primary_artist(artist)]

    if album:
        audio["album"] = [album]
    eff_date = _effective_date(year, release_date)
    if eff_date:
        audio["date"] = [eff_date]
    if track_number is not None:
        audio["tracknumber"] = [str(int(track_number))]
    if total_tracks:
        audio["tracktotal"] = [str(int(total_tracks))]
    if disc_number is not None:
        audio["discnumber"] = [str(int(disc_number))]
    if total_discs:
        audio["disctotal"] = [str(int(total_discs))]
    eff_genre = genre or ("Podcast" if is_podcast else "")
    if eff_genre:
        audio["genre"] = [eff_genre]
    if isrc:
        audio["isrc"] = [str(isrc)]
    if label:
        audio["organization"] = [str(label)]
    if copyright_text:
        audio["copyright"] = [str(copyright_text)]
    if bpm:
        try:
            audio["bpm"] = [str(int(round(float(bpm))))]
        except (TypeError, ValueError):
            pass
    if explicit is not None:
        audio["itunesadvisory"] = ["1" if explicit else "2"]
    rg = _format_replaygain(replaygain_track_gain)
    if rg:
        audio["replaygain_track_gain"] = [rg]
    if comment:
        audio["comment"] = [str(comment)]
        if is_podcast:
            audio["description"] = [str(comment)]
    if is_podcast:
        audio["podcast"] = ["1"]
    if lyrics:
        audio["lyrics"] = [lyrics]

    if cover_url:
        cover_data = _fetch_cover(cover_url)
        if cover_data:
            mime, _ = detect_image_mime(cover_data)
            pic = Picture()
            pic.type = 3  # 3 = Cover (front)
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = cover_data
            audio.clear_pictures()
            audio.add_picture(pic)
            logger.info(f"Cover art embedded (FLAC, {mime}): {cover_url}")
        else:
            logger.warning("Cover download returned empty bytes (FLAC)")

    audio.save()


def _tag_mp4(
    path: Path,
    title: str,
    artist: str,
    album: str,
    year: str,
    track_number: int | None,
    genre: str,
    cover_url: str | None,
    album_artist: str = "",
    lyrics: str | None = None,
    *,
    disc_number: int | None = None,
    total_discs: int | None = None,
    total_tracks: int | None = None,
    isrc: str = "",
    label: str = "",
    copyright_text: str = "",
    bpm: int | float | None = None,
    explicit: bool | None = None,
    replaygain_track_gain: float | str | None = None,
    comment: str = "",
    release_date: str = "",
    is_podcast: bool = False,
) -> None:
    """Write atom tags + cover art to an M4A/MP4/AAC file."""
    audio = MP4(str(path))
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags

    tags["\xa9nam"] = [title]
    tags["\xa9ART"] = [artist]
    tags["aART"] = [album_artist or _primary_artist(artist)]

    if album:
        tags["\xa9alb"] = [album]
    eff_date = _effective_date(year, release_date)
    if eff_date:
        tags["\xa9day"] = [eff_date]
    if track_number is not None:
        tags["trkn"] = [(int(track_number), int(total_tracks or 0))]
    if disc_number is not None:
        tags["disk"] = [(int(disc_number), int(total_discs or 0))]
    eff_genre = genre or ("Podcast" if is_podcast else "")
    if eff_genre:
        tags["\xa9gen"] = [eff_genre]
    if copyright_text:
        tags["cprt"] = [str(copyright_text)]
    if bpm:
        try:
            tags["tmpo"] = [int(round(float(bpm)))]
        except (TypeError, ValueError):
            pass
    if explicit is not None:
        tags["rtng"] = [1 if explicit else 2]
    if isrc:
        tags["----:com.apple.iTunes:ISRC"] = [MP4FreeForm(str(isrc).encode("utf-8"))]
    if label:
        tags["----:com.apple.iTunes:LABEL"] = [MP4FreeForm(str(label).encode("utf-8"))]
    rg = _format_replaygain(replaygain_track_gain)
    if rg:
        tags["----:com.apple.iTunes:replaygain_track_gain"] = [MP4FreeForm(rg.encode("utf-8"))]
    if comment:
        tags["\xa9cmt"] = [str(comment)]
        if is_podcast:
            tags["desc"] = [str(comment)[:255]]
            tags["ldes"] = [str(comment)]
    if is_podcast:
        tags["pcst"] = True
    if lyrics:
        tags["\xa9lyr"] = [lyrics]

    if cover_url:
        cover_data = _fetch_cover(cover_url)
        if cover_data:
            mime, _ = detect_image_mime(cover_data)
            img_fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            tags["covr"] = [MP4Cover(cover_data, imageformat=img_fmt)]
            logger.info(f"Cover art embedded (MP4, {mime}): {cover_url}")
        else:
            logger.warning("Cover download returned empty bytes (MP4)")

    audio.save()


def _tag_opus(
    path: Path,
    title: str,
    artist: str,
    album: str,
    year: str,
    track_number: int | None,
    genre: str,
    cover_url: str | None,
    album_artist: str = "",
    lyrics: str | None = None,
    *,
    disc_number: int | None = None,
    total_discs: int | None = None,
    total_tracks: int | None = None,
    isrc: str = "",
    label: str = "",
    copyright_text: str = "",
    bpm: int | float | None = None,
    explicit: bool | None = None,
    replaygain_track_gain: float | str | None = None,
    comment: str = "",
    release_date: str = "",
    is_podcast: bool = False,
) -> None:
    """Write Vorbis comment tags + cover art to an Opus file."""
    audio = OggOpus(str(path))
    if audio.tags is None:
        audio.add_tags()

    audio["title"] = [title]
    audio["artist"] = [artist]
    audio["albumartist"] = [album_artist or _primary_artist(artist)]
    if album:
        audio["album"] = [album]
    eff_date = _effective_date(year, release_date)
    if eff_date:
        audio["date"] = [eff_date]
    if track_number is not None:
        audio["tracknumber"] = [str(int(track_number))]
    if total_tracks:
        audio["tracktotal"] = [str(int(total_tracks))]
    if disc_number is not None:
        audio["discnumber"] = [str(int(disc_number))]
    if total_discs:
        audio["disctotal"] = [str(int(total_discs))]
    eff_genre = genre or ("Podcast" if is_podcast else "")
    if eff_genre:
        audio["genre"] = [eff_genre]
    if isrc:
        audio["isrc"] = [str(isrc)]
    if label:
        audio["organization"] = [str(label)]
    if copyright_text:
        audio["copyright"] = [str(copyright_text)]
    if bpm:
        try:
            audio["bpm"] = [str(int(round(float(bpm))))]
        except (TypeError, ValueError):
            pass
    if explicit is not None:
        audio["itunesadvisory"] = ["1" if explicit else "2"]
    rg = _format_replaygain(replaygain_track_gain)
    if rg:
        audio["replaygain_track_gain"] = [rg]
    if comment:
        audio["comment"] = [str(comment)]
        if is_podcast:
            audio["description"] = [str(comment)]
    if is_podcast:
        audio["podcast"] = ["1"]
    if lyrics:
        audio["lyrics"] = [lyrics]

    if cover_url:
        cover_data = _fetch_cover(cover_url)
        if cover_data:
            mime, _ = detect_image_mime(cover_data)
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = cover_data
            audio["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
            logger.info(f"Cover art embedded (Opus, {mime}): {cover_url}")
        else:
            logger.warning("Cover download returned empty bytes (Opus)")

    audio.save()


def _tag_mp3(
    path: Path,
    title: str,
    artist: str,
    album: str,
    year: str,
    track_number: int | None,
    genre: str,
    cover_url: str | None,
    album_artist: str = "",
    lyrics: str | None = None,
    *,
    disc_number: int | None = None,
    total_discs: int | None = None,
    total_tracks: int | None = None,
    isrc: str = "",
    label: str = "",
    copyright_text: str = "",
    bpm: int | float | None = None,
    explicit: bool | None = None,
    replaygain_track_gain: float | str | None = None,
    comment: str = "",
    release_date: str = "",
    is_podcast: bool = False,
) -> None:
    """Write ID3 tags + cover art to an MP3 file."""
    try:
        tags = ID3(str(path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.delall("TIT2")
    tags["TIT2"] = TIT2(encoding=3, text=title)
    tags.delall("TPE1")
    tags["TPE1"] = TPE1(encoding=3, text=artist)
    tags.delall("TPE2")
    tags["TPE2"] = TPE2(encoding=3, text=album_artist or _primary_artist(artist))

    if album:
        tags.delall("TALB")
        tags["TALB"] = TALB(encoding=3, text=album)
    eff_date = _effective_date(year, release_date)
    if eff_date:
        tags.delall("TDRC")
        tags["TDRC"] = TDRC(encoding=3, text=eff_date)
    if track_number is not None:
        tags.delall("TRCK")
        trck_val = f"{int(track_number)}/{int(total_tracks)}" if total_tracks else str(int(track_number))
        tags["TRCK"] = TRCK(encoding=3, text=trck_val)
    if disc_number is not None:
        tags.delall("TPOS")
        tpos_val = f"{int(disc_number)}/{int(total_discs)}" if total_discs else str(int(disc_number))
        tags["TPOS"] = TPOS(encoding=3, text=tpos_val)
    eff_genre = genre or ("Podcast" if is_podcast else "")
    if eff_genre:
        tags.delall("TCON")
        tags["TCON"] = TCON(encoding=3, text=eff_genre)
    if isrc:
        tags.delall("TSRC")
        tags["TSRC"] = TSRC(encoding=3, text=str(isrc))
    if label:
        tags.delall("TPUB")
        tags["TPUB"] = TPUB(encoding=3, text=str(label))
    if copyright_text:
        tags.delall("TCOP")
        tags["TCOP"] = TCOP(encoding=3, text=str(copyright_text))
    if bpm:
        try:
            tags.delall("TBPM")
            tags["TBPM"] = TBPM(encoding=3, text=str(int(round(float(bpm)))))
        except (TypeError, ValueError):
            pass
    if explicit is not None:
        tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text="1" if explicit else "2"))
    rg = _format_replaygain(replaygain_track_gain)
    if rg:
        tags.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text=rg))
    if is_podcast:
        tags.add(TXXX(encoding=3, desc="PODCAST", text="1"))
    if comment:
        tags.delall("COMM")
        tags["COMM::eng"] = COMM(encoding=3, lang="eng", desc="", text=str(comment))
    if lyrics:
        tags.delall("USLT")
        tags["USLT::eng"] = USLT(encoding=3, lang="eng", desc="", text=lyrics)

    if cover_url:
        cover_data = _fetch_cover(cover_url)
        if cover_data:
            mime, _ = detect_image_mime(cover_data)
            tags.delall("APIC")
            tags["APIC"] = APIC(
                encoding=3,
                mime=mime,
                type=3,
                desc="Cover",
                data=cover_data,
            )
            logger.info(f"Cover art embedded (MP3, {mime}): {cover_url}")
        else:
            logger.warning("Cover download returned empty bytes (MP3)")

    tags.save(str(path), v2_version=3)


def tag_track(
    file_path: str,
    title: str,
    artist: str,
    album: str = "",
    year: str = "",
    track_number: int | None = None,
    genre: str = "",
    cover_url: str | None = None,
    album_artist: str = "",
    lyrics: str | None = None,
    *,
    disc_number: int | None = None,
    total_discs: int | None = None,
    total_tracks: int | None = None,
    isrc: str = "",
    label: str = "",
    copyright_text: str = "",
    bpm: int | float | None = None,
    explicit: bool | None = None,
    replaygain_track_gain: float | str | None = None,
    comment: str = "",
    release_date: str = "",
    is_podcast: bool = False,
) -> bool:
    """
    Write tags (+ optional cover art + optional lyrics) to an MP3, FLAC, Opus, or M4A/AAC file.

    Returns True on success.
    """
    path = Path(file_path)
    if not path.exists():
        logger.error(f"File not found for tagging: {file_path}")
        return False

    suffix = path.suffix.lower()
    extra = {
        "disc_number": disc_number,
        "total_discs": total_discs,
        "total_tracks": total_tracks,
        "isrc": isrc,
        "label": label,
        "copyright_text": copyright_text,
        "bpm": bpm,
        "explicit": explicit,
        "replaygain_track_gain": replaygain_track_gain,
        "comment": comment,
        "release_date": release_date,
        "is_podcast": is_podcast,
    }

    try:
        if suffix == ".flac":
            _tag_flac(path, title, artist, album, year, track_number, genre, cover_url, album_artist, lyrics, **extra)

        elif suffix == ".mp3":
            _tag_mp3(path, title, artist, album, year, track_number, genre, cover_url, album_artist, lyrics, **extra)

        elif suffix == ".opus":
            _tag_opus(path, title, artist, album, year, track_number, genre, cover_url, album_artist, lyrics, **extra)

        else:
            # .m4a, .mp4, .aac, …
            _tag_mp4(path, title, artist, album, year, track_number, genre, cover_url, album_artist, lyrics, **extra)

        logger.info(f"Tags written to: {path.name}")
        return True

    except Exception as exc:
        logger.error(f"Tagging failed for {path.name}: {exc}", exc_info=True)
        return False
