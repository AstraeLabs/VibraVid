# 10.04.26

import logging
import re
from urllib.parse import urljoin

from VibraVid.core.manifest._hls_vars import parse_hls_defines, substitute_hls_vars
from VibraVid.core.velora.util._catchup import parse_iso8601_utc

logger = logging.getLogger(__name__)
_MEDIA_SEQUENCE_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")
_BYTERANGE_RE = re.compile(r"#EXT-X-BYTERANGE:(\d+)(?:@(\d+))?")


def parse_hls_variant_playlist(
    content: str,
    base_url: str,
    enc_override: dict | None = None,
    ad_block_filter=None,
    master_vars: dict[str, str] | None = None,
) -> tuple[list[dict], str | None]:
    """
    Parse an HLS *variant* (media) playlist.

    Returns a tuple of:
        - List of segment dicts: {"url", "number", "enc"}
        - Optional init segment URL (from EXT-X-MAP)

    ``ad_block_filter`` is an optional service-provided callback
    ``fn(blocks, content) -> set[str|None] | None`` receiving the parsed
    EXT-X-MAP blocks (``{"init", "segments"}``) plus the raw playlist and
    returning the init URLs to keep (``None`` = keep all). The core only
    enforces; the service decides.
    """
    # Each block: {"init": Optional[str], "segments": List[Dict]}
    blocks: list[dict] = []
    current_block: dict | None = None
    current_enc: dict = {"method": "NONE", "key_url": None, "iv": None}
    pending_byterange: tuple[int, int | None] | None = None  # (length, offset if the playlist gives it)
    byterange_next_offset = 0
    byterange_prev_url: str | None = None
    sequence_m = _MEDIA_SEQUENCE_RE.search(content)
    media_sequence = int(sequence_m.group(1)) if sequence_m else 0
    discontinuity = False
    current_pdt: float | None = None
    hls_vars = parse_hls_defines(content, base_url, master_vars=master_vars)

    def _ensure_block(init: str | None, init_headers: dict | None = None) -> dict:
        block = {"init": init, "segments": [], "init_headers": init_headers}
        blocks.append(block)
        return block

    lines = content.splitlines()
    i = 0
    playlist_idx = 0
    while i < len(lines):
        line = lines[i].strip()

        if line.startswith("#EXT-X-BYTERANGE:"):
            m = _BYTERANGE_RE.match(line)
            if m:
                pending_byterange = (int(m.group(1)), int(m.group(2)) if m.group(2) is not None else None)

        elif line.startswith("#EXT-X-KEY:"):
            method_m = re.search(r"METHOD=([^,\s\"]+)", line)
            uri_m = re.search(r'URI="([^"]+)"', line)
            iv_m = re.search(r"IV=0x([0-9a-fA-F]+)", line, re.I)
            current_enc = {
                "method": method_m.group(1).upper() if method_m else "NONE",
                "key_url": urljoin(base_url, substitute_hls_vars(uri_m.group(1), hls_vars)) if uri_m else None,
                "iv": iv_m.group(1).lower().zfill(32) if iv_m else None,
            }

        elif line.startswith("#EXT-X-MAP:"):
            uri_m = re.search(r'URI="([^"]+)"', line)
            init_url = urljoin(base_url, substitute_hls_vars(uri_m.group(1), hls_vars)) if uri_m else None
            range_m = re.search(r'BYTERANGE="(\d+)(?:@(\d+))?"', line)
            init_headers = None
            if range_m:  # the init is a slice of a file that also holds the media
                start = int(range_m.group(2) or 0)
                init_headers = {"Range": f"bytes={start}-{start + int(range_m.group(1)) - 1}"}
            current_block = _ensure_block(init_url, init_headers)

        elif line == "#EXT-X-DISCONTINUITY":
            discontinuity = True

        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            current_pdt = parse_iso8601_utc(line.split(":", 1)[1].strip())

        elif line.startswith("#EXTINF:"):
            dur_m = re.match(r"#EXTINF:([\d.]+)", line)
            seg_duration = float(dur_m.group(1)) if dur_m else 0.0
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
                skipped = lines[i].strip()
                if skipped.startswith("#EXT-X-BYTERANGE:"):
                    m = _BYTERANGE_RE.match(skipped)
                    if m:
                        pending_byterange = (int(m.group(1)), int(m.group(2)) if m.group(2) is not None else None)
                elif skipped == "#EXT-X-DISCONTINUITY":
                    discontinuity = True
                i += 1

            if i < len(lines):
                seg_url = substitute_hls_vars(lines[i].strip(), hls_vars)
                if seg_url and not seg_url.startswith("#"):
                    if current_block is None:
                        current_block = _ensure_block(None)

                    resolved_url = urljoin(base_url, seg_url)

                    # BYTERANGE offsets with no explicit @offset continue from the end
                    # of the previous range *within the same URI*; a URI change (even
                    # back to a previously-seen file) resets the implicit cursor per spec.
                    if resolved_url != byterange_prev_url:
                        byterange_next_offset = 0
                    byterange_prev_url = resolved_url

                    # Apply any encryption override to the segment's encryption info.
                    seg_enc = dict(current_enc)
                    if enc_override:
                        seg_enc.update(enc_override)

                    seg_dict = {
                        "url": resolved_url,
                        "enc": seg_enc,
                        "duration": seg_duration,
                        "playlist_idx": playlist_idx,
                        "sequence": media_sequence + playlist_idx,
                    }
                    if current_pdt is not None:
                        seg_dict["program_date_time"] = current_pdt
                        current_pdt += seg_duration
                    if discontinuity:
                        seg_dict["discontinuity"] = True
                        discontinuity = False
                    if current_block["init_headers"]:
                        seg_dict["init_headers"] = current_block["init_headers"]
                    playlist_idx += 1
                    if pending_byterange is not None:
                        length, offset = pending_byterange
                        start = byterange_next_offset if offset is None else offset
                        byterange_next_offset = start + length
                        seg_dict["headers"] = {"Range": f"bytes={start}-{start + length - 1}"}
                        pending_byterange = None

                    current_block["segments"].append(seg_dict)
            i += 1
            continue

        i += 1

    if not blocks:
        return [], None

    if ad_block_filter is not None:
        try:
            keep = ad_block_filter(blocks, content)
        except Exception as exc:
            logger.debug(f"HLS ad block filter failed, keeping all blocks: {exc}")
            keep = None
        if keep is not None:
            keep_set = set(keep)
            filtered = [b for b in blocks if b["init"] in keep_set]
            if filtered:
                dropped = len(blocks) - len(filtered)
                if dropped:
                    logger.info(f"HLS ad decision: dropped {dropped} ad block(s), keeping {len(filtered)}")
                blocks = filtered
            else:
                logger.warning("HLS ad decision would drop all blocks, keeping everything")

    # Pick the dominant block (the feature), tie-broken by total duration.
    best = max(blocks, key=lambda b: (len(b["segments"]), sum(s["duration"] for s in b["segments"])))
    if len(blocks) > 1:
        logger.info(f"HLS playlist has {len(blocks)} init blocks (sizes: {[len(b['segments']) for b in blocks]}); keeping the dominant block with {len(best['segments'])} segments")

    segments = best["segments"]
    for seg_num, seg in enumerate(segments):
        seg["number"] = seg_num

    return segments, best["init"]


def parse_hls_live_playlist(
    content: str,
    base_url: str,
    enc_override: dict | None = None,
    ad_block_filter=None,
    master_vars: dict[str, str] | None = None,
) -> tuple[list[dict], str | None, int, int, bool]:
    """Parse a live HLS playlist and return all relevant scheduling metadata."""
    segments, init_url = parse_hls_variant_playlist(content, base_url, enc_override, ad_block_filter, master_vars=master_vars)

    td_m = re.search(r"#EXT-X-TARGETDURATION:(\d+)", content)
    target_duration: int = int(td_m.group(1)) if td_m else 6

    seq_m = _MEDIA_SEQUENCE_RE.search(content)
    media_sequence: int = int(seq_m.group(1)) if seq_m else 0

    is_ended: bool = "#EXT-X-ENDLIST" in content
    return segments, init_url, target_duration, media_sequence, is_ended
