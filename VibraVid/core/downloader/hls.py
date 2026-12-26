# 17.10.24

import logging
import os
from collections.abc import Callable

from rich.console import Console

from VibraVid.core.downloader.util._display import display_selected_only_enabled
from VibraVid.core.drm.manager import DRMManager
from VibraVid.core.drm.system import DRMType, _DRMSystems
from VibraVid.core.manifest.stream import Stream, track_label
from VibraVid.core.muxing.helper.sub import extract_embedded_cc
from VibraVid.core.muxing.helper.video.hybrid import split_other_tracks
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.core.utils.language import resolve_iso639_2, subtitle_flags
from VibraVid.core.velora.util.formatting import (
    parse_max_segments as _parse_max_segments,
)
from VibraVid.core.velora.util.formatting import (
    parse_max_time as _parse_max_time,
)
from VibraVid.utils import config_manager
from VibraVid.utils.http_client import get_headers

from .base import BaseDownloader, DownloadResult
from .drm_keys import effective_manual_key, fetch_drm_keys, selected_video_height

console = Console()
logger = logging.getLogger(__name__)

EXTENSION_OUTPUT = config_manager.config.get("PROCESS", "extension")
SKIP_DOWNLOAD = config_manager.config.get_bool("DOWNLOAD", "skip_download")
EXTRACT_EMBEDDED_CC = config_manager.config.get_bool("DOWNLOAD", "extract_embedded_cc", default=False)


class HLS_Downloader(BaseDownloader):
    def __init__(
        self,
        m3u8_url: str | None = None,
        m3u8_content: str | None = None,
        headers: dict[str, str] | None = None,
        manifest_refresh_fn: Callable[[], str | None] | None = None,
        license_url: str | None = None,
        license_headers: dict[str, str] | None = None,
        license_certificate: str | None = None,
        license_data: dict | None = None,
        license_request_fn: Callable[[bytes, dict], bytes] | None = None,
        output_path: str | None = None,
        drm_preference=DRMType.WIDEVINE,
        key: str | None = None,
        cookies: dict[str, str] | None = None,
        max_segments: int | None = None,
        max_time=None,
        other_tracks: list | None = None,
        chapters: list | None = None,
        poster_url: str | None = None,
        sanitize_path: bool = True,
        hls_method: str | None = None,
        hls_key: bytes | None = None,
        hls_iv: bytes | None = None,
        has_drm: bool = False,
        custom_filters: dict | None = None,
        display_selected_only: bool = False,
        ad_decision_fn: Callable[[str, str | None, dict | None], dict] | None = None,
        embedded_audio_language: str | None = None,
        required_audio_languages: list[str] | None = None,
    ):
        """
        Parameters:
            - m3u8_url: M3U8 manifest URL to download.
            - m3u8_content: Content of the M3U8 manifest already downloaded (string). If provided, skips the HTTP fetch.
            - headers: HTTP headers for requests (auth, user-agent, etc).
            - manifest_refresh_fn: Optional function to call to refresh the manifest content during download. Should return the new manifest content as a string, or None to keep using the original.
            - license_url: DRM license server URL for Widevine/PlayReady.
            - license_headers: HTTP headers for DRM license requests.
            - license_certificate: Widevine certificate (base64) for license challenge.
            - license_data: Extra fields merged into the license request body (e.g. PlayReady SOAP envelope data).
            - license_request_fn: Optional callback (challenge bytes -> license bytes) for services whose license endpoint is a custom signed API call instead of a plain POST.
            - output_path: Output file path. Default: "download.{EXTENSION_OUTPUT}".
            - key: Manual decryption key (hex format) if known.
            - cookies: HTTP cookies for authenticated requests.
            - max_segments: Maximum number of segments to download (for testing). Default: None (all).
            - max_time: Maximum content duration to download, e.g. "01:00:00" or 3600 seconds. Default: None (all).
            - chapters: Chapter markers to inject into the muxed output, e.g. [{"name": str, "seconds": int}]. Default: context_tracker.chapters.
            - poster_url: Poster/still image URL to embed in the muxed output. Default: context_tracker.poster_url.
            - has_drm: Whether this stream is DRM-protected. Default False (skip the expensive per-track child-playlist
              DRM resolution, only fetching one representative playlist for live/VOD detection). Automatically forced
              to True regardless of this value if license_url/license_data/license_request_fn/key are provided.
        """
        self.m3u8_url = self._resolve_url(str(m3u8_url).strip()) if m3u8_url else None
        self.m3u8_content = m3u8_content
        self.headers = headers or get_headers()
        self.manifest_refresh_fn = manifest_refresh_fn
        self.ad_decision_fn = ad_decision_fn

        self.license_url = str(license_url).strip() if license_url else None
        self.license_headers = license_headers or self.headers
        self.license_certificate = license_certificate
        self.license_data = license_data
        self.license_request_fn = license_request_fn
        self.drm_preference = drm_preference
        self.key = effective_manual_key(key)
        # Auto-override: real DRM args always imply DRM, regardless of the caller-supplied flag.
        self.has_drm = has_drm or bool(license_url or license_data or license_request_fn or key)
        if self.has_drm and not has_drm:
            logger.info("HLS_Downloader: has_drm auto-forced to True (DRM args were provided)")

        self.cookies = cookies or {}
        self.max_segments = _parse_max_segments(
            max_segments if max_segments is not None else context_tracker.max_segments
        )
        self.max_time = _parse_max_time(max_time if max_time is not None else context_tracker.max_time)
        self.other_tracks = other_tracks or []
        self.custom_filters = custom_filters or None
        self.embedded_audio_language = embedded_audio_language
        self.required_audio_languages = required_audio_languages or []
        self.display_selected_only = display_selected_only_enabled(display_selected_only)
        self.chapters = chapters if chapters is not None else context_tracker.chapters
        self.poster_url = context_tracker.poster_url or poster_url or context_tracker.fallback_poster_url
        context_tracker.poster_url = self.poster_url

        # Manual override for HLS segment encryption (method/key/iv), bypassing manifest parsing. Useful for testing or non-standard streams.
        self.hls_enc_override: dict | None = None
        if hls_method or hls_key or hls_iv:
            self.hls_enc_override = {}
            if hls_method:
                self.hls_enc_override["method"] = "AES-128" if hls_method == "AES_128" else "NONE"
            if hls_key:
                self.hls_enc_override["key_bytes"] = hls_key
            if hls_iv:
                self.hls_enc_override["iv"] = hls_iv.hex()
        logger.info(f"Initialized HLS_Downloader with URL: {self.m3u8_url}, License URL: {self.license_url}, DRM Pref: {self.drm_preference}, Max Segments: {self.max_segments}, Max Time: {self.max_time}")

        self.drm_manager = DRMManager.for_site(context_tracker.site_name)
        if context_tracker.audio_filter and self.required_audio_languages and output_path:
            output_path = str(output_path)
            audio_tag = "+".join(dict.fromkeys(resolve_iso639_2(language).upper()
                                             for language in self.required_audio_languages))
            if "%(language)" in output_path:
                output_path = output_path.replace("%(language)", audio_tag)
            elif f"[{audio_tag}]" not in os.path.basename(output_path):
                stem, ext = os.path.splitext(output_path)
                output_path = f"{stem} [{audio_tag}]{ext}"
        super().__init__(output_path, "_hls_temp", sanitize_path=sanitize_path)

    def _collect_drm_from_streams(self, streams: list) -> dict[str, list[dict]]:
        """
        Read PSSH data directly from Stream.drm (DRMInfo) on selected streams.

        Returns::

            {
              DRMType.WIDEVINE: [{'pssh': '...', 'kid': '...', 'type': 'Widevine'}, ...],
              DRMType.PLAYREADY: [{'pssh': '...', 'kid': '...', 'type': 'PlayReady'}, ...],
              DRMType.FAIRPLAY: [{'uri': '...', 'kid': '...', 'type': 'FairPlay'}, ...],
            }
        """
        result: dict[str, list[dict]] = {DRMType.WIDEVINE: [], DRMType.PLAYREADY: [], DRMType.FAIRPLAY: []}
        seen: dict[str, set] = {DRMType.WIDEVINE: set(), DRMType.PLAYREADY: set(), DRMType.FAIRPLAY: set()}
        kid_labels: dict[str, list] = {}

        for s in streams:
            if not (getattr(s, "selected", False) or getattr(s, "dv_companion", False) or getattr(s, "extra_quality", "")):
                continue

            drm = getattr(s, "drm", None)
            label = track_label(s)

            # Sub-parse variant if no DRM found yet and variant URL exists. Skipped entirely
            # when the stream is known to be DRM-free (self.has_drm=False) to avoid a useless fetch.
            if self.has_drm and not (drm and drm.is_encrypted()) and s.playlist_url:
                try:
                    from VibraVid.core.manifest.m3u8 import HLSParser

                    parser = HLSParser(self.m3u8_url, self.headers, has_drm=self.has_drm)
                    variant_drm, _ = parser.parse_variant(s.playlist_url)
                    if variant_drm and variant_drm.is_encrypted():
                        s.drm = variant_drm
                        drm = variant_drm
                        logger.info(f"Found DRM info in variant playlist: {s.playlist_url}")
                except Exception as exc:
                    logger.error(f"Failed to sub-parse variant {s.playlist_url} for DRM: {exc}")

            if not (drm and drm.is_encrypted()):
                continue

            stream_kids: set = set()
            stream_dts: list = []

            # Every KID this stream's manifest declared, not just the "primary" one
            kids = [k for k in (drm.get_all_kids() or []) if k and k != "N/A"]
            if not kids:
                kid_val = getattr(drm, "kid", None) or getattr(drm, "default_kid", None)
                kids = [kid_val] if kid_val and kid_val != "N/A" else ["N/A"]

            for dt in drm.get_all_drm_types():  # DRMType.WIDEVINE, DRMType.PLAYREADY, DRMType.FAIRPLAY, DRMType.UNKNOWN
                if dt not in result:
                    continue

                pssh = drm.get_pssh_for(dt)

                for kid in kids:
                    entry_pssh = pssh
                    if not entry_pssh and dt == DRMType.WIDEVINE and kid != "N/A":
                        try:
                            entry_pssh = _DRMSystems.build_widevine_pssh_from_kid(kid)
                            logger.info(f"HLS: synthesized Widevine PSSH from KID {kid}")
                        except Exception as exc:
                            logger.debug(f"HLS: Widevine PSSH synthesis failed: {exc}")

                    # Dedup on (pssh, kid): audio and video often share one PSSH box
                    # but carry different per-track KIDs — collapsing on PSSH alone
                    # drops one track's KID and the license fetch never asks for it.
                    dedup_key = (entry_pssh, (kid or "").replace("-", "").strip().lower())
                    if not entry_pssh or dedup_key in seen[dt]:
                        continue
                    seen[dt].add(dedup_key)

                    if kid and kid != "N/A" and label:
                        kid_norm = kid.replace("-", "").strip().lower()
                        labels = kid_labels.setdefault(kid_norm, [])
                        if label not in labels:
                            labels.append(label)

                    if dt == DRMType.FAIRPLAY:
                        fp_pssh = (
                            _DRMSystems.build_fairplay_pssh(entry_pssh, kid if kid and kid != "N/A" else None)
                            if str(entry_pssh).lower().startswith("skd:")
                            else entry_pssh
                        )
                        entry = {
                            "pssh": fp_pssh,
                            "uri": entry_pssh,
                            "kid": kid,
                            "type": "FairPlay",
                            "label": label,
                        }
                    else:
                        entry = {
                            "pssh": entry_pssh,
                            "kid": kid,
                            "type": "Widevine" if dt == DRMType.WIDEVINE else "PlayReady",
                            "label": label,
                        }

                    # Services whose license server demands the manifest's own key URI read this in their license_request_fn
                    key_uri = drm.get_key_uri(dt, entry_pssh)
                    if key_uri:
                        entry["key_uri"] = key_uri

                    result[dt].append(entry)
                    stream_kids.add(kid)
                    if dt not in stream_dts:
                        stream_dts.append(dt)

        # Merge every selected track's label onto each surviving entry so a key
        # shared across tracks is stored with the full quality it unlocks
        for entries in result.values():
            for entry in entries:
                kid_norm = (entry.get("kid") or "").replace("-", "").strip().lower()
                merged = kid_labels.get(kid_norm)
                if merged:
                    entry["label"] = " + ".join(merged)

        return result

    def _collect_drm_from_m3u8(self, raw_m3u8_path: str | None) -> dict[str, list[dict]]:
        """
        Fallback: run M3U8Parser on the saved raw manifest to find PSSH data.
        Imported lazily — if the parser is unavailable the method returns {} gracefully.
        """
        result: dict[str, list[dict]] = {DRMType.WIDEVINE: [], DRMType.PLAYREADY: [], DRMType.FAIRPLAY: []}
        try:
            from VibraVid.core.manifest.m3u8 import HLSParser as M3U8Parser

            content = None
            if raw_m3u8_path and os.path.exists(raw_m3u8_path):
                with open(raw_m3u8_path, encoding="utf-8") as f:
                    content = f.read()

            parser = M3U8Parser(self.m3u8_url, self.headers, content=content)
            drm_info = parser.get_drm_info()  # -> {'widevine': [...], 'playready': [...], 'fairplay': [...]}

            for entry in drm_info.get("widevine", []):
                result[DRMType.WIDEVINE].append(
                    {
                        "pssh": entry["pssh"],
                        "kid": entry.get("kid", "N/A"),
                        "type": "Widevine",
                        "key_uri": entry.get("key_uri"),
                    }
                )
            for entry in drm_info.get("playready", []):
                result[DRMType.PLAYREADY].append(
                    {
                        "pssh": entry["pssh"],
                        "kid": entry.get("kid", "N/A"),
                        "type": "PlayReady",
                        "key_uri": entry.get("key_uri"),
                    }
                )
            for entry in drm_info.get("fairplay", []):
                uri_val = entry["uri"]
                kid_val = entry.get("kid", "N/A")
                fp_pssh = (
                    _DRMSystems.build_fairplay_pssh(uri_val, kid_val if kid_val and kid_val != "N/A" else None)
                    if str(uri_val).lower().startswith("skd:")
                    else uri_val
                )
                result[DRMType.FAIRPLAY].append(
                    {
                        "pssh": fp_pssh,
                        "uri": uri_val,
                        "kid": kid_val,
                        "type": "FairPlay",
                        "key_uri": entry.get("key_uri"),
                    }
                )
        except Exception as exc:
            logger.error(f"_collect_drm_from_m3u8 error: {exc}")

        return result

    def _fetch_keys(self, drm_psshs: dict[str, list[dict]], streams: list | None = None) -> list[str]:
        """Dispatch key fetch to DRMManager using the configured drm_preference"""
        return fetch_drm_keys(
            self.drm_manager,
            drm_psshs,
            preference=self.drm_preference,
            license_url=self.license_url,
            license_headers=self.license_headers,
            key=self.key,
            license_data=self.license_data,
            license_certificate=self.license_certificate,
            license_request_fn=self.license_request_fn,
            fairplay=True,
            swallow_errors=True,
            height=None if streams is None else selected_video_height(streams),
        )

    def _collect_embedded_cc(self, streams: list) -> list:
        """Find EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS renditions (CEA-608/708 baked into the video elementary stream, no separate playlist"""
        if not EXTRACT_EMBEDDED_CC:
            return []

        matches = []
        for s in streams:
            if getattr(s, "type", "") != "subtitle" or not getattr(s, "is_cc", False):
                continue
            if getattr(s, "playlist_url", None) or getattr(s, "segments", None):
                continue

            # Captions inside the video are closed captions by definition: "-ss cc" / "eng_cc" ask for them
            lang = getattr(s, "resolved_language", "") or getattr(s, "language", "") or ""
            if self.media_downloader._ext_track_matches({"language": lang, "cc": True}, "subtitle"):
                matches.append(s)

        if matches:
            langs = [getattr(s, "resolved_language", "") or getattr(s, "language", "") or "und" for s in matches]
            logger.info(f"HLS: {len(matches)} embedded CLOSED-CAPTIONS stream(s) matched select_subtitle filter ({langs}) — will attempt extraction from merged video after download")
        return matches

    def _prepare_subtitle_tracks_for_merge(self, subtitle_tracks: list, video_path: str | None = None) -> list:
        """Hook for subclasses to materialize subtitle assets right before muxing. CC extraction reads straight from the raw (video-only) source."""
        embedded = getattr(self, "_embedded_cc_streams", None)
        if not embedded or not video_path or not os.path.exists(video_path):
            return subtitle_tracks

        for s in embedded:
            lang = getattr(s, "resolved_language", "") or getattr(s, "language", "") or "und"
            console.print(f"\n[cyan]Found CC in manifest for [red]{lang}[cyan], trying extraction...")
            srt_path = os.path.join(self.output_dir, f"{self.filename_base}.{lang}_cc.srt")
            result = extract_embedded_cc(video_path, srt_path, getattr(s, "instream_id", None))
            if result:
                console.print(f"[yellow]    Extracted embedded CC subtitle: [green]{lang}")
                tag = f"{lang}_cc"
                subtitle_tracks.append(
                    {
                        "path": result,
                        "name": tag,
                        "language": tag,
                        "size": os.path.getsize(result),
                        **subtitle_flags(tag),
                    }
                )
            else:
                console.print(f"[yellow]    No embedded CC caption data found for '{lang}'")

        return subtitle_tracks

    def start(self) -> DownloadResult:
        """
        Execute the full HLS download pipeline.
        Returns ``(output_path, cancelled)`` — cancelled=True means abort.
        """
        if not self.m3u8_url and not self.m3u8_content:
            logger.error("HLS_Downloader.start called without manifest URL/content")
            return DownloadResult(None, False, "No HLS manifest URL (source unavailable)")

        precheck = self._precheck(self.m3u8_url)
        if precheck is not None:
            return precheck

        self.media_downloader = self._new_media_downloader(
            self.m3u8_url,
            self.headers,
            self.m3u8_content,
            "hls",
            has_drm=self.has_drm,
            ad_decision_fn=self.ad_decision_fn,
        )
        self.media_downloader.other_tracks = self.other_tracks
        self.media_downloader.custom_filters = {
            **(self.custom_filters or {}), "embedded_audio_language": self.embedded_audio_language,
        }
        self.media_downloader.display_selected_only = self.display_selected_only
        self.media_downloader.hls_enc_override = self.hls_enc_override
        other_videos, other_audios, other_subtitles = split_other_tracks(self.other_tracks)

        if other_subtitles:
            self.media_downloader.external_subtitles = other_subtitles

        if other_videos or other_audios:
            self.media_downloader.external_other_tracks = other_videos + other_audios

        if self.chapters:
            logger.info(f"Adding {len(self.chapters)} external chapter(s).")

        self._update_status("Parsing HLS ...")

        streams = self.media_downloader.parse_stream(show_table=context_tracker.should_print and not context_tracker.hide_manifest_info)

        no_match = self._no_match_result()
        if no_match is not None:
            return no_match

        self._promote_single_audio_tracks()
        without_download = self._without_download()
        if without_download is not None:
            return without_download

        self._embedded_cc_streams = self._collect_embedded_cc(streams)
        if not self._embedded_cc_streams and not self.embedded_audio_language:
            # The streaming-mux fast path builds a plain ffmpeg command with no
            # per-input filtering -- embedded CEA-608/708 captions need the
            # extraction step _join_media_ffmpeg() does, so skip the fast path
            # whenever there's any to preserve.
            self._maybe_enable_streaming_mux()

        # ── DRM key fetch ─────────────────────────────────────────────────────
        raw_m3u8 = str(self.media_downloader.raw_m3u8) if self.media_downloader.raw_m3u8 else None

        # Primary: PSSH from Stream.drm (populated by HLSParser)
        drm_psshs = self._collect_drm_from_streams(streams)
        is_protected = bool(drm_psshs.get(DRMType.WIDEVINE) or drm_psshs.get(DRMType.PLAYREADY) or drm_psshs.get(DRMType.FAIRPLAY))

        # Fallback: scan raw manifest via M3U8Parser
        if not is_protected and raw_m3u8:
            logger.info("No PSSH in Stream objects — falling back to M3U8Parser")
            drm_psshs = self._collect_drm_from_m3u8(raw_m3u8)
            is_protected = bool(drm_psshs.get(DRMType.WIDEVINE) or drm_psshs.get(DRMType.PLAYREADY) or drm_psshs.get(DRMType.FAIRPLAY))

        # Vault/CDM resolution runs whenever DRM is detected
        if is_protected or self.key or self.license_request_fn:
            keys = self._fetch_keys(drm_psshs, streams)

            if keys:
                self.media_downloader.set_key(keys)
                self._attach_key_fallback(drm_psshs)
            elif is_protected:
                console.print("[red]Warning: DRM detected but no decryption keys found")
        else:
            keys = []

        # ── Download ──────────────────────────────────────────────────────────
        self._log_tracks_json(streams, keys, self.m3u8_url)
        if SKIP_DOWNLOAD or context_tracker.skip_download or context_tracker.capture_keys is not None or context_tracker.exporting:
            return self._skip_download_result()

        self._create_media_players()

        self._warn_low_disk(streams)
        self._update_status("Downloading ...")
        print()

        status = self.media_downloader.start_download()

        # ── Guards → merge → finalize (shared tail)
        return self._finish_from_status(status)

    def _promote_single_audio_tracks(self) -> None:
        """Audio taken from another catalog's HLS playlist (``single_audio`` other tracks) joins the main download."""
        md = self.media_downloader
        promoted, kept = [], []
        for track in self.other_tracks:
            kind = str(track.get("type") or "").split(":")[0].strip().lower()
            if track.get("single_audio") and kind in ("audio", "aud") and track.get("url"):
                promoted.append(track)
            else:
                kept.append(track)
        if not promoted:
            return

        languages = set()
        for track in promoted:
            language = track.get("language") or "und"
            stream = Stream(type="audio", language=language, name=track.get("name") or "", selected=True)
            stream.id = f"aud:{language}:catalog"
            stream.playlist_url = track["url"]
            stream.format = "hls"
            md.streams.append(stream)
            languages.add(language)
            logger.info(f"Audio {language} from another catalog joins the main download: {track['url'].split('?')[0]}")

        # The external rows shown in the track table stand for the tracks now downloaded as real streams
        md.streams = [
            s for s in md.streams
            if not (s.is_external and s.type == "audio" and s.id == "EXT" and (s.language or "und") in languages)
        ]
        self.other_tracks = kept
        md.other_tracks = kept
        md.external_other_tracks = [t for t in (md.external_other_tracks or []) if t not in promoted]

    def _merge_files(self, status: dict) -> str | None:
        merged = super()._merge_files(status)
        required = getattr(self, "required_audio_languages", None) or []
        if merged and required:
            from VibraVid.core.muxing.helper.video import get_media_metadata
            from VibraVid.core.utils.audio_selection import matches_audio_language
            actual = [
                track.get("language_bcp47") or track.get("language")
                for track in get_media_metadata(merged).get("audio_tracks") or []
            ]
            if not actual or any(not matches_audio_language(actual, language) for language in required):
                self.error = "The final file does not contain every requested available audio track"
                return None
        return merged
