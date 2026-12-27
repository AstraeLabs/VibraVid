# 10.12.23

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.prompt import Prompt

from VibraVid.cli.command.download import handle_direct_download, handle_import
from VibraVid.cli.command.equivalent_command import equivalent_command_builder
from VibraVid.cli.command.global_search import global_search as call_global_search
from VibraVid.cli.command.limits import add_limit_arguments, apply_limits
from VibraVid.cli.command.queue import add_queue_arguments, handle_queue_dispatch
from VibraVid.cli.site_menu import SiteMenu
from VibraVid.core.downloader.util._export import get_written_exports
from VibraVid.core.run_plan import (  # noqa: F401 (normalize_lang_list: kept importable from here)
    OPTIONS,
    RunPlan,
    RunPlanError,
    normalize_lang_list,
)
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.services._base import load_search_functions
from VibraVid.services._base.site_extra_args import (
    SiteLoginError,
    resolve_persisted_site_options,
    run_site_login,
    run_site_logout,
)
from VibraVid.services._base.site_loader import site_codes
from VibraVid.setup import CLI_ORIGIN, validate_cdm_settings
from VibraVid.setup.binary_paths import binary_paths
from VibraVid.setup.system import (
    _initialize_paths,
    get_ffmpeg_path,
    get_ffprobe_path,
)
from VibraVid.utils import (
    config_manager,
    disk_cache,
    get_log_file_path,
    os_manager,
    setup_logger,
    start_message,
)
from VibraVid.utils.bootstrap import _startup_prefetch
from VibraVid.utils.hooks import execute_hooks, get_last_hook_context
from VibraVid.utils.upload import binary_update, git_update
from VibraVid.utils.upload.update import (
    auto_check_enabled,
    check_for_updates,
    maybe_auto_update_binaries,
    update_command,
)
from VibraVid.utils.upload.version import __title__, __version__

console = Console()
msg = Prompt()
logger = logging.getLogger(__name__)

COLOR_MAP = {"anime": "red", "serie": "dark_orange", "song": "grey35", "live": "magenta", "tor": "yellow"}
CATEGORY_ALIASES = {"film_serie": "serie", "podcast": "song"}  # services declaring Film_Serie -> Serie, Podcast -> Song
CATEGORY_LABELS = {"serie": "Serie/Film"}

_VERSION_FLAGS = {
    "FFmpeg": ["-version"],
    "FFprobe": ["-version"],
    "dovi_tool": ["--version"],
    "mkvmerge": ["--version"],
    "mkvpropedit": ["--version"],
    "yt-dlp": ["--version"],
    "deno": ["--version"],
}
_DRM_ALIASES = {"wv": "widevine", "pr": "playready", "fr": "fairplay", "fp": "fairplay"}


def run_function(func: Callable[..., None], search_terms: str | None = None, selections: dict | None = None) -> None:
    """Run function once or indefinitely based on close_console flag."""
    if selections:
        func(search_terms, selections=selections)
    else:
        func(search_terms)


def force_exit():
    """Force script termination in any context."""
    os_manager.wait_pending_deletes()
    logger.info("Forcing script termination.")
    sys.exit(0)


def _prescan_site_arg(argv):
    """Scan raw argv for -i value before argparse runs."""
    for i, tok in enumerate(argv):
        if tok == "-i" and i + 1 < len(argv):
            return argv[i + 1]

    return None


def _resolve_site_module(site_value, search_functions):
    """Resolve a -i value (name or index) to its loaded module, or None if no match."""
    if not site_value:
        return None

    key = site_value.strip().lower()
    codes = site_codes(func.module_name for func in search_functions.values())
    for func in search_functions.values():
        if key == str(func.indice) or key == func.module_name.lower() or key == codes.get(func.module_name.lower()):
            try:
                return func.get_module()
            except Exception:
                logger.debug(f"Could not eagerly load site module for '{site_value}' while building CLI options", exc_info=True)
                return None

    return None


def _has_help_flag(argv):
    """Whether -h/--help was passed (checked before argparse runs, to branch help display)."""
    return any(tok in ("-h", "--help") for tok in argv)


def _print_site_only_help(site_value, site_module):
    """Print ONLY this site's own CLI options (skips the generic parser dump entirely) and exit."""
    register = getattr(site_module, "register_cli_args", None)
    site_name = getattr(site_module, "__name__", str(site_module)).rsplit(".", 1)[-1]
    mini_parser = argparse.ArgumentParser(
        prog=f"manual.py -i {site_value} ...",
        description=f'Site-specific options for "{site_name}" (-i {site_value})',
        formatter_class=argparse.RawTextHelpFormatter,
    )

    register(mini_parser)
    mini_parser.print_help()
    raise SystemExit(0)


def _drm_name(value: str) -> str:
    """argparse type for --drm: lower-case, with wv/pr as short names."""
    value = str(value).strip().lower()
    return _DRM_ALIASES.get(value, value)


def setup_argument_parser(search_functions, site_module=None, extra_site_modules=None):
    """Setup and return configured argument parser."""
    module_info = {}
    for func in search_functions.values():
        module_info[func.module_name] = func.indice

    available_names = ", ".join(sorted(module_info.keys()))
    available_indices = ", ".join([f"{idx}={name.capitalize()}" for name, idx in sorted(module_info.items(), key=lambda x: x[1])])
    codes = site_codes(module_info)
    available_codes = ", ".join([f"{codes[name.lower()]}={name.capitalize()}" for name in sorted(module_info, key=module_info.get)])

    parser = argparse.ArgumentParser(
        description="Script to download movies, series and anime.",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=f"Sites by name:  {available_names}\nSites by index: {available_indices}\nSites by code:  {available_codes}",
    )
    parser.add_argument("--migrate-config", nargs="?", metavar="DIR", help="Migrate config.json/login.json locally (default: Conf); use --migrate-config --help for migration options")

    # ── Search & selection
    search_group = parser.add_argument_group("Search & selection")
    search_group.add_argument("-s", "--search", default=None, metavar="QUERY", help="Search terms")
    search_group.add_argument("-i", dest="site", type=str, metavar="NAME|INDEX|CODE", help="Target site (name, index or short code)")
    search_group.add_argument("--global", dest="global_search", action="store_true", help="Search across all sites")
    search_group.add_argument("--category", type=int, metavar="N", help="Category filter for global search\n  1=Anime  2=Movies/Series  3=Series  4=Movies",)
    search_group.add_argument("--item", type=int, default=None, metavar="N", help="Select the Nth search result directly, 0-based (requires -i and --search)",)
    search_group.add_argument("--item-title", dest="item_title", type=str, default=None, metavar="TITLE", help="With --item: pick the result whose title matches TITLE (and --item-year) instead of trusting the index, which can shift between searches")
    search_group.add_argument("--item-year", dest="item_year", type=int, default=None, metavar="YEAR", help="With --item-title: also require this release year")
    search_group.add_argument("--year", type=str, metavar="RANGE", help='Year filter, e.g. "2020" or "1990-2015"')

    # ── Series navigation
    series_group = parser.add_argument_group("Series navigation")
    series_group.add_argument("-S", "--season", type=str, default=None, metavar="SEL", help='Season selection, e.g. "1", "1-3", "*"')
    series_group.add_argument("-E", "--episode", type=str, default=None, metavar="SEL", help='Episode selection, e.g. "1", "1-5", "*"')

    # ── Track selection
    track_group = parser.add_argument_group("Track selection")
    track_group.add_argument("-sv", "--video", type=str, metavar="SPEC", help='Video track filter (e.g. "best", "1080p", "r=1080:c=hvc1:f=best")')
    track_group.add_argument("-sa", "--audio", "--audio-langs", dest="audio", type=str, metavar="SPEC", help='Audio track filter (e.g. "ita|it", "l=ita:c=aac:f=best", "ita|eng,AAC;ger,EAC3" for a codec per group; "ad" / "normal" for the audio descriptions / the main audio of every language, "ita_ad" / "ita_normal" for one)')
    track_group.add_argument("-ss", "--subtitle", "--sub-langs", dest="subtitle", type=str, metavar="SPEC", help='Subtitle track filter (e.g. "ita|eng"; "forced", "sdh", "cc" or "normal" for that kind in every language; "ita_forced", "ita_normal" for one language); also the subtitle languages for --yt-dlp')
    track_group.add_argument("--skip-no-match", dest="skip_no_match", action="store_true", help="Skip the whole download if -sv/-sa/-ss matches no track, instead of falling back to the best available one")
    track_group.add_argument("--extra-video", dest="extra_video", type=str, metavar="QUALITIES", help='Also save the title at these qualities, each in its own file with the same audio, subtitles and chapters: their video is downloaded together with the other tracks (e.g. "1080p", "1080p,720p")')

    # ── Download options
    dl_opts = parser.add_argument_group("Download options")
    dl_opts.add_argument("--extension", type=str, metavar="EXT", help="Output container (mkv, mp4)")
    dl_opts.add_argument("--use_proxy", action="store_const", const=True, default=None, help="Route requests through configured proxy")
    dl_opts.add_argument("--use-curl-cffi", dest="use_curl_cffi", action="store_const", const=True, default=None, help="Download segments via curl_cffi (browser TLS impersonation) instead of Velora — for sites where individual segments are Cloudflare-protected")
    dl_opts.add_argument( "--proxy-scope", dest="proxy_scope", type=str, choices=["scrap", "down", "scrap+down"], metavar="scrap|down|scrap+down", help="Where to apply the proxy: scraping only, downloads only, or both")
    dl_opts.add_argument("--vpn", dest="vpn", metavar="NODE", default=None, help="Route this run through a VPN node of [VPN] provider (e.g. v2rayN): a country (IT, US, Japan), part of a node name, several with commas (JP,US), 'active' (the node selected in the VPN app) or 'off'. See --vpn-list")
    dl_opts.add_argument("--close-console", dest="close_console", type=str, choices=["true", "false"],metavar="true|false", help="Exit after last download (overrides config)")
    dl_opts.add_argument("--no-vault-cache", dest="bypass_vault_cache", action="store_const", const=True, default=None, help="Bypass DRM key vault cache; force a fresh CDM license request every run (for dynamic/time-sensitive tokens)")
    dl_opts.add_argument("--cdm", dest="cdm", action="append", metavar="CDM", default=None, help="CDM for this run, overriding login.toml and config.toml: a .wvd/.prd file name, 'search', or a remote CDM id. Repeatable (one per DRM system); JSON accepted for quality rules")
    dl_opts.add_argument("--user-profile", dest="user_profile", metavar="N|NAME", default=None, help="Account profile for this run, overriding 'profile' in login.toml: its number in the service's profile list (1, 2, ...) or its name. Only for services that support profile selection")
    dl_opts.add_argument("--delay", dest="delay", type=int, metavar="SECONDS", default=None, help="Seconds to wait after each movie/episode (same as DOWNLOAD.delay_after_download in config.toml, for this run only; 0 = no wait)")
    dl_opts.add_argument("--http-version", dest="http_version", choices=["1.1", "2", "3"], default=None, help="HTTP version Velora uses for segment downloads (default: 1.1 — safest for ~99%% of CDNs). Use 2 for CDNs with aggressive anti-bot fingerprinting that block HTTP/1.1-only ALPN (e.g. phncdn/Pornhub)")
    dl_opts.add_argument("--max-speed", dest="max_speed_mbps", type=float, metavar="MB/s", default=None, help="Cap the segment download rate in MB/s (0 = unlimited). Applies to each stream (video/audio) separately. Useful for CDNs that throttle clients exceeding a speed threshold")
    dl_opts.add_argument("--no-decrypt", dest="skip_decrypt", action="store_true", help="Debug switch: don't decrypt at all (neither in-flight per-segment nor the post-download pass)")
    dl_opts.add_argument("--no-livemux", dest="no_livemux", action="store_true", help="Disable the streaming-mux fast path for this run and always fall back to the normal post-download join_media() pass. Fast path is on by default")
    dl_opts.add_argument("--livemux", dest="force_livemux", action="store_true", help="Force-enable the streaming-mux fast path for this run even if process.live_mux (login.toml) / PROCESS.use_live_mux (config.toml) are not true. Encrypted tracks still need live decryption")
    dl_opts.add_argument("--no-live-decrypt", dest="no_live_decrypt", action="store_true", help="Disable in-flight (per-segment) decryption for this run: segments are decrypted after the download instead. In-flight decryption is on only with process = { live_decrypt = true } in login.toml (per service) or DOWNLOAD.use_live_decrypt = true")
    dl_opts.add_argument("--no-concurrent", dest="no_concurrent", action="store_true", help="Download video, audio and subtitles sequentially instead of simultaneously for this run. Concurrent download is on by default")
    dl_opts.add_argument("--log-decryptor-output", dest="log_decryptor_output", action="store_const", const=True, default=None, help="Write flux's own stdout+stderr lines to the log file as they run, tagged with the engine name (e.g. [FLUX]) instead of [INFO]")
    dl_opts.add_argument("--sidecars", dest="write_sidecars", action="store_const", const=True, default=None, help="Write a Kodi/Jellyfin/Emby <name>.nfo plus a poster (films) or thumb (episodes) next to each downloaded file, only for a reliable metadata match (overrides DOWNLOAD.write_sidecars)")
    dl_opts.add_argument("--no-sidecars", dest="write_sidecars", action="store_const", const=False, help="Do not write .nfo/image sidecar files for this run")
    dl_opts.add_argument("--metadata-provider", dest="metadata_provider", type=str, metavar="PROVIDERS", help="Metadata source(s) for the sidecars, tried in order: tmdb, imdb, tvdb (e.g. tmdb,imdb or tvdb). IMDb needs no key; TVDB needs TVDB_API_KEY")
    dl_opts.add_argument("--plain-progress", dest="progress_mode", action="store_const", const="lines", help="Print one plain line per track every few seconds instead of live bars redrawn in place (readable in logs, pipes and terminals that garble the bars)")
    dl_opts.add_argument("--no-progress", dest="progress_mode", action="store_const", const="none", help="Print no download progress at all (bars or lines)")
    dl_opts.add_argument("--progress-interval", dest="progress_interval", type=float, metavar="SECONDS", help="Seconds between lines with --plain-progress (default 5)")
    dl_opts.add_argument("--abc", dest="abc", action="store_true", help="Anonymize printed kid/key pairs, masking alternating characters with '?'")
    dl_opts.add_argument("--resolve-only", dest="resolve_only", action="store_true",help="Only resolve & cache the master playlist without downloading.",)
    dl_opts.add_argument("--skip-download", dest="skip_download", action="store_true", help="Skip the download for this run (same as DOWNLOAD.skip_download = true in config.toml, without editing it)")
    dl_opts.add_argument("--export", dest="export_file", nargs="?", const="", default=None, metavar="FILE", help="Resolve tracks and keys but don't download: write them to a JSON file (default: .cache/export/<site>_<type>_<title>.json) to download later with --import. Works with MP4/HLS/DASH/ISM. The file holds the keys")
    dl_opts.add_argument("--export-minimal", dest="export_minimal", action="store_true", help="With --export: leave every link (manifest, mp4 and per-track) and the track list out of the file. The file can then no longer be used with --import")
    dl_opts.add_argument("--export-keys", dest="export_keys", nargs="?", const="", default=None, metavar="FILE", help="Resolve the keys but don't download: write only {\"kid\": \"key\"} to a JSON file (default: .cache/export/<site>_<type>_<title>_keys.json). Can be used together with --export")

    # ── Remote server
    remote_group = parser.add_argument_group("Remote server")
    remote_group.add_argument("--server", dest="server", nargs="?", const="", default=None, metavar="NAME", help="Resolve on a remote VibraVid server (Conf/remote.json -> remote_services) and download locally. NAME may be omitted when only one server is configured. Needs -i SITE and -s QUERY")
    remote_group.add_argument("--server-opt", dest="server_opt", action="append", metavar="KEY=VALUE", help="Service option forwarded to the server (e.g. drm=playready, store=US, atmos=true). Repeatable")

    # ── Direct download
    dl_group = parser.add_argument_group("Direct download (--down)")
    dl_group.add_argument("--down", metavar="URL", help="Stream URL to download directly (MP4 / HLS / DASH / ISM)")
    dl_group.add_argument("--import", dest="import_file", metavar="FILE", help="Download every entry of a JSON file written by --export, in sequence (no search, no CDM needed when the keys were exported).")
    dl_group.add_argument("--type", dest="stream_type", choices=["auto", "mp4", "hls", "dash", "ism", "yt-dlp"], default="auto", help="Force the stream type instead of auto-detecting (default: auto)")
    dl_group.add_argument("-o", "--output", metavar="PATH", help="Output file path (extension auto-appended if omitted)")
    dl_group.add_argument("--headers", action="append", metavar="Key:Value", help="HTTP header. Repeatable.")
    dl_group.add_argument("--license-url", dest="license_url", metavar="URL", help="DRM license server URL (Widevine / PlayReady)")
    dl_group.add_argument("--license-headers", dest="license_headers", action="append", metavar="Key:Value", help="HTTP header for DRM license request. Repeatable.")
    dl_group.add_argument("--key", action="append", metavar="KID:KEY", help="Decryption key in KID:KEY hex format. Repeatable.")
    dl_group.add_argument("--drm", type=_drm_name, choices=["widevine", "playready", "fairplay"], default=None, help="DRM system: widevine (wv), playready (pr) or fairplay (fr/fp) (default: widevine)")
    dl_group.add_argument("--hls-method", dest="hls_method", choices=["AES_128", "NONE"], default=None, help="Override the HLS segment encryption method, ignoring the manifest's own #EXT-X-KEY tag (or supplying one when it has none). NONE forces every segment to be treated as already clear (skips decrypt); AES_128 forces AES-128-CBC (pair with --hls-key/--hls-iv).")
    dl_group.add_argument("--hls-key", dest="hls_key", metavar="HEX|BASE64|FILE", default=None, help="Raw AES-128 key to use instead of fetching URI= from the manifest's #EXT-X-KEY tag.")
    dl_group.add_argument("--hls-iv", dest="hls_iv", metavar="HEX", default=None, help="IV to use instead of the manifest's IV=0x... (or the implicit per-segment IV).")
    dl_group.add_argument("--channel", dest="channel", metavar="SEL", default=None, help="IPTV M3U channel to select (1-based index, exact name, or substring) when --down points to an IPTV M3U playlist.")
    dl_group.add_argument("--live-from-start", dest="live_from_start", action="store_true", help="Start live HLS/DASH recording from the beginning of the available DVR/timeshift buffer instead of the live edge.")
    dl_group.add_argument("--catchup-range", dest="catchup_range", metavar="START-END", default=None, help="Live catch-up / timeshift window: 'START-END' in ISO-8601 UTC (e.g. 2026-12-27T15:00:00Z-2026-12-27T15:30:00Z), epoch seconds, or relative offset (e.g. -30m).")
    add_limit_arguments(dl_group)

    dl_group.add_argument("--skip-content-check", dest="skip_content_check", action="store_true", help="Skip the preflight HEAD content-type check for MP4 direct downloads (--type mp4). Needed for single-use download URLs where a HEAD request consumes the link.")
    dl_group.add_argument("--skip-sanitize", dest="skip_sanitize", action="store_true", help="Use the -o output path verbatim (MP4/HLS/DASH/ISM direct downloads), skipping path sanitization (which transliterates non-ASCII characters). Use when the caller already built/created the exact destination path.")
    dl_group.add_argument("--meta-title", dest="meta_title", metavar="TITLE", help='Title metadata for this --down invocation (feeds DB/Vault "Claudio database" caching/upload and other title-dependent hooks, which are otherwise skipped for raw --down downloads). Set automatically on --down entries built by --resolve-only.')
    dl_group.add_argument("--meta-type", dest="meta_type", metavar="TYPE", help="Media type metadata for this --down invocation (e.g. Film, TV).")
    dl_group.add_argument("--meta-season", dest="meta_season", type=int, metavar="N", help="Season number metadata for this --down invocation.")
    dl_group.add_argument("--meta-episode", dest="meta_episode", type=int, metavar="N", help="Episode number metadata for this --down invocation.")
    dl_group.add_argument("--meta-site", dest="meta_site", metavar="NAME", help="Site/service name metadata for this --down invocation (e.g. streamingcommunity).")
    dl_group.add_argument("--yt-dlp", dest="yt_dlp_url", metavar="URL", help="Download with yt-dlp (supports YouTube, Twitter, Vimeo, etc.)")
    dl_group.add_argument("--format", dest="format", metavar="SPEC", help="yt-dlp format selector (default: bestvideo+bestaudio/best)")
    dl_group.add_argument("--list-formats", dest="list_formats", action="store_true", help="List available yt-dlp formats for the URL and exit")
    dl_group.add_argument("--interactive-format", dest="interactive_format", action="store_true", help="Show the available yt-dlp formats and prompt for the format ID before downloading")
    dl_group.add_argument("--extract-audio", dest="extract_audio", action="store_true", help="Extract audio with yt-dlp")
    dl_group.add_argument("--audio-format", dest="audio_format", metavar="FORMAT", help="Audio format for yt-dlp extraction (e.g. mp3, m4a, wav, opus)")
    dl_group.add_argument("--audio-quality", dest="audio_quality", metavar="QUALITY", help="Audio quality for yt-dlp extraction (e.g. 0, 5, 8k); Rakuten TV: audio layout 2.0 (stereo AAC, default) or 5.1 (E-AC-3)")
    dl_group.add_argument("--playlist-end", dest="playlist_end", type=int, metavar="N", help="Only process the first N entries of a playlist")
    dl_group.add_argument("--write-subs", dest="write_subs", action="store_true", help="Write subtitles")
    dl_group.add_argument("--write-auto-subs", dest="write_auto_subs", action="store_true", help="Write auto-generated subtitles")
    dl_group.add_argument("--cookies-from-browser", dest="cookies_from_browser", metavar="BROWSER", help="Load cookies from a browser for yt-dlp (e.g. chrome, firefox, edge, 'chrome:Profile 1'). Fixes YouTube's 'Sign in to confirm you're not a bot' page.")
    dl_group.add_argument("--cookies", dest="cookies_file", metavar="FILE", help="Netscape cookies.txt file passed to yt-dlp as --cookies. Alternative to --cookies-from-browser.")
    dl_group.add_argument("--extractor-args", dest="extractor_args", action="append", metavar="IE:ARGS", help="Extra yt-dlp extractor arguments, repeatable (e.g. 'youtube:player_client=web_safari').")

    # ── Utility
    util_group = parser.add_argument_group("Utility")
    util_group.add_argument("--tui", action="store_true", help="Launch the Textual Terminal User Interface (TUI)")
    util_group.add_argument("--no-log", action="store_true", help="Disable log file for this run")
    util_group.add_argument("--no-manifest-info", action="store_true", help="Don't print the parsed manifest/streams table")
    util_group.add_argument("-UP", "--update", action="store_true", help="Auto-update to latest version (binary only)")
    util_group.add_argument("--skip-update-check", action="store_true", help="Skip the automatic interactive CLI update check")
    util_group.add_argument("--check-update", action="store_true", help="Check GitHub Releases for a newer version and exit (no download)")
    util_group.add_argument("--binary-update", dest="binary_update", action="store_true", help="Check all managed binaries, including yt-dlp and Deno, against AstraeLabs/Binary")
    util_group.add_argument("--dep", action="store_true", help="Show dependency paths (config, services, binaries)")
    util_group.add_argument("--vpn-list", dest="vpn_list", action="store_true", help="List the nodes of the [VPN] provider grouped by country (the values --vpn takes), then exit")
    util_group.add_argument("--vault-import", dest="vault_import", metavar="PATH", help="Send the keys of a local vault .db (or every vault.db in a folder, e.g. .cache/services) to the server of [DRM.vault.default], then exit. The server skips keys it already has. The service is the folder name under .cache/services/, else --meta-site, else 'generic'")
    util_group.add_argument("--vault-import-all", dest="vault_import_all", action="store_true", help="With --vault-import: send the keys already imported again too")
    util_group.add_argument("--vault-import-dry-run", dest="vault_import_dry_run", action="store_true", help="With --vault-import: only count the keys to send")
    util_group.add_argument("--clear", dest="clear", action="store_true", help="Delete the cached login/session tokens of the service selected with -i before running (use after changing account/cookies). Requires -i; never touches other services.")
    util_group.add_argument("--login", dest="login", nargs="?", const="", default=None, metavar="TYPE", help="Log in to the service selected with -i now (TV code pairing, or what the service asks for), like 'Log in / pair device' in the GUI/TUI, then exit. TYPE only for a service with several logins (e.g. tv or phone)")
    util_group.add_argument("--logout", dest="logout", action="store_true", help="Forget the saved login of the service selected with -i (its cached sessions), then exit; credentials typed in login.toml stay. With --login: log in again from scratch")
    util_group.add_argument("--version", action="version", version=f"{__title__} {__version__}")

    # ── Queue
    add_queue_arguments(parser)

    # ── Site-specific options (only added, and thus only shown in --help, when -i targets this module).
    site_option_dests = []
    register = getattr(site_module, "register_cli_args", None) if site_module else None
    if callable(register):
        try:
            site_option_dests = list(register(parser) or [])
        except Exception:
            logger.warning(f"register_cli_args() failed for site module '{getattr(site_module, '__name__', site_module)}'", exc_info=True,)

    extra_help_sections = []
    for extra_module in extra_site_modules or []:
        if extra_module is site_module:
            continue

        extra_register = getattr(extra_module, "register_cli_args", None)
        if callable(extra_register):
            try:
                mini_parser = argparse.ArgumentParser(add_help=False, formatter_class=argparse.RawTextHelpFormatter, prog="")
                extra_register(mini_parser)
                if any(g._group_actions for g in mini_parser._action_groups):
                    _, _, section = mini_parser.format_help().partition("\n\n")
                    if section:
                        extra_help_sections.append(section.rstrip("\n"))
            except Exception:
                logger.warning(f"register_cli_args() failed for site module '{getattr(extra_module, '__name__', extra_module)}'", exc_info=True,)

    if extra_help_sections:
        parser.epilog = "\n\n".join(extra_help_sections) + "\n\n" + parser.epilog

    logger.debug("Argument parser set up with available sites and options.")
    return parser, site_option_dests


def apply_config_updates(args) -> RunPlan:
    """Check and apply this run's download options (-sv/-sa/-ss, --extension, --cdm, ...): for this run only, config.toml is never written."""
    plan = RunPlan.from_args(args).check()
    plan.apply_for_process()
    return plan


def _apply_config_options_early(argv) -> None:
    """Apply the options that stand for a config.toml value (--extension, -sa, ...) before the `-i` service is loaded.

    A service has to be loaded to know its own options, so before the real parser exists; and it reads settings such as the extension once, at import.
    Whatever this pass cannot read is left to the real parser, which applies (and reports) everything again.
    """
    early = [option.dest for option in OPTIONS if option.config and option.dest != "vpn"]  # checking a VPN node reads the whole node list, and no service needs it to load
    parser, _ = setup_argument_parser({})
    parser.allow_abbrev = False  # an option of the service may be the beginning of a generic one

    def refuse(message):
        raise ValueError(message)

    parser.error = refuse
    try:
        args, _ = parser.parse_known_args(argv)
        plan = RunPlan.from_args(argparse.Namespace(**{dest: getattr(args, dest, None) for dest in early}))
        if not plan.problems():
            plan.apply_config_for_process()
    except ValueError as exc:
        logger.debug(f"Options not applied before loading the service: {exc}")


def _apply_interactive_site_options(selected_module_name, site_module_name):
    """Apply site-specific options from the selected module to the context tracker."""
    if selected_module_name == site_module_name:
        return
    
    context_tracker.site_options = {
        **(context_tracker.site_options or {}),
        **resolve_persisted_site_options(selected_module_name),
    }


def build_site_options(args, parser, site_option_dests, site_module_name):
    """Merge this run's site-specific CLI values with the site's `args` from login.toml"""
    persisted = resolve_persisted_site_options(site_module_name) if site_module_name else {}
    site_options = {"drm": getattr(args, "drm", None), "user_profile": getattr(args, "user_profile", None)}
    for dest in site_option_dests:
        cli_val = getattr(args, dest, None)
        if cli_val != parser.get_default(dest):
            site_options[dest] = cli_val  # explicit CLI flag wins
        else:
            site_options[dest] = persisted.get(dest, cli_val)

    global_key = getattr(args, "key", None)
    if global_key:
        site_options["key"] = global_key

    return site_options


def build_function_mappings(search_functions):
    """Build mappings between indices/names and functions."""
    input_to_function = {}
    choice_labels = {}
    module_name_to_function = {}

    codes = site_codes(func.module_name for func in search_functions.values())
    for func in search_functions.values():
        module_name = func.module_name
        module_name_to_function[module_name.lower()] = func
        module_name_to_function.setdefault(codes[module_name.lower()], func)  # short code, resolved like a name (-i)

        site_index = str(func.indice)
        input_to_function[site_index] = func
        use_for = func.use_for.lower()
        choice_labels[site_index] = (module_name.capitalize(), CATEGORY_ALIASES.get(use_for, use_for))

    logger.debug(f"Built function mappings: {input_to_function.keys()} and module names: {module_name_to_function.keys()}")
    return input_to_function, choice_labels, module_name_to_function


def clear_args_error(args):
    """Error message when --clear, --login or --logout is used without -i (they never act globally), else None."""
    if getattr(args, "clear", False) and not getattr(args, "site", None):
        return "--clear requires -i <service>: it only clears the cache of the selected service."
    if (getattr(args, "login", None) is not None or getattr(args, "logout", False)) and not getattr(args, "site", None):
        return "--login / --logout require -i <service>: they only act on the selected service."
    return None


def handle_service_login(args, site_name: str | None) -> bool | None:
    """--logout then --login on the service of -i; None when neither was asked."""
    login_kind = getattr(args, "login", None)
    logout = getattr(args, "logout", False)
    ok = True
    if login_kind is None and not logout:
        return None
    if not site_name:
        console.print(f"[red]Unknown site: '{args.site}'.")
        return False

    context_tracker.site_name = site_name
    try:
        if logout:
            ok = run_site_logout(site_name)
        if ok and login_kind is not None:
            ok = run_site_login(site_name, login_kind or None)
    except SiteLoginError as exc:
        console.print(f"[red]{escape(str(exc))}")
        return False
    except (KeyboardInterrupt, EOFError):
        console.print("[yellow]Login cancelled")
        return False
    except Exception as exc:
        logger.debug(f"--login/--logout failed for {site_name}", exc_info=True)
        console.print(f"[red]{site_name}: {escape(str(exc))}")
        return False

    console.print(f"[green]{site_name}: {'logged in' if login_kind is not None else 'logged out'}" if ok else f"[red]{site_name}: login failed")
    return ok


def _resolve_item_index(media_list, index: int, title: str | None, year: int | None) -> int:
    """Index of the result matching *title* (and *year*); falls back to *index* when nothing matches."""
    if not title:
        return index

    def norm(value) -> str:
        return " ".join(re.sub(r"[^\w\s]", "", str(value or "").lower()).split())

    wanted = norm(title)
    for pos, entry in enumerate(media_list):
        name = getattr(entry, "name", None) or getattr(entry, "title", None)
        if norm(name) != wanted:
            continue
        entry_year = str(getattr(entry, "year", "") or "").split("-")[0].strip()
        if year is not None and entry_year.isdigit() and int(entry_year) != year:
            continue
        return pos

    logger.warning(f"--item-title '{title}' not found among {len(media_list)} results, using --item {index}.")
    return index


def handle_direct_site_selection(args, input_to_function, module_name_to_function, search_terms, selections=None):
    """Handle direct site selection via command line."""
    if not args.site:
        return False

    site_key = str(args.site).strip().lower()
    func_to_run = input_to_function.get(site_key) or module_name_to_function.get(site_key)

    if func_to_run is None:
        console.print(f"[red]Unknown site: '{args.site}'.")
        logger.warning(f"User provided unknown site: '{args.site}'")
        return False

    context_tracker.cli_site = args.site

    if getattr(args, "clear", False):
        service = func_to_run.module_name
        removed = disk_cache.clear_service(service)
        if removed:
            console.print(f"[yellow][+][/yellow] --clear: removed {removed} cached file(s) for {service}")
        else:
            console.print(f"[yellow][+][/yellow] --clear: no cached data for {service}")

    # Direct result selection by index (--item N, 0 = first result)
    requested_index = args.item
    if requested_index is not None and search_terms:
        try:
            database = func_to_run(search_terms, get_onlyDatabase=True, selections=selections)
        except Exception as e:
            console.print(f"[yellow]Direct item search failed ({e}). Falling back to interactive mode.")
            logger.warning(f"Direct item search raised an exception, falling back to interactive mode: {e}")
            database = None

        media_list = getattr(database, "media_list", None) if database else None
        if media_list:
            requested_index = _resolve_item_index(media_list, requested_index, getattr(args, "item_title", None), getattr(args, "item_year", None))
            if 0 <= requested_index < len(media_list):
                logger.info(f"Direct item selection: executing result at index {requested_index} directly.")
                context_tracker.cli_search = search_terms
                context_tracker.cli_item = requested_index
                item = media_list[requested_index]
                item_dict = item.__dict__.copy() if hasattr(item, "__dict__") else {}
                func_to_run(direct_item=item_dict, selections=selections)
                return True
            else:
                console.print(f"[red]--item {requested_index} is out of range (found {len(media_list)} results). Falling back to interactive mode.")
                logger.warning(f"--item {requested_index} out of range for {len(media_list)} results.")
        else:
            console.print("[yellow]No results found. Falling back to interactive mode.")
            logger.info("Direct item selection enabled but no results found for search terms.")

    run_function(func_to_run, search_terms=search_terms, selections=selections)
    return True


def _show_update_notice(info: dict) -> None:
    if not info["available"]:
        return
    
    tag = info["latest"]
    tag_url = tag if str(tag).startswith("v") else f"v{tag}"
    link = f"[link=https://github.com/AstraeLabs/VibraVid/releases/tag/{tag_url}]{tag}[/link]"
    if info["mode"] == "installer":
        hint = "Run with [#FFD60A]-UP [#00BCD4]to auto-update"
    else:
        hint = f"Update with: [#FFD60A]{update_command(info['mode'])}"
    console.print(f"\n[red]   New [#00BCD4]version available: [#FFD60A]{link} [dim]·[/] [#00BCD4]{hint}\n")


def get_user_site_selection(args, choice_labels):
    """Get site selection from user (interactive or category-based)."""
    if sys.stdin.isatty() and sys.stdout.isatty():
        return SiteMenu(choice_labels, COLOR_MAP, console, CATEGORY_LABELS).run()

    counts: dict[str, int] = {}
    for _key, (_name, cat) in choice_labels.items():
        counts[cat] = counts.get(cat, 0) + 1
        
    legend_text = "  ".join(
        [f"[{color}]{CATEGORY_LABELS.get(cat, cat.capitalize())}({counts.get(cat, 0)})[/{color}]" for cat, color in COLOR_MAP.items()]
    )
    console.print(f"\n  [cyan]Category: {legend_text}")
    console.print()

    choice_keys = list(choice_labels.keys()) + ["global"]
    name_width = max([len(label[0]) for label in choice_labels.values()] + [len("(global) Global")])
    cell_width = name_width + 4  # "12:" + space + name
    site_entries = [
        f"[{COLOR_MAP.get(label[1], 'white')}]{key:>2}:[/] [cyan]{label[0]:<{name_width}}[/cyan]"
        for key, label in choice_labels.items()
    ] + [f"[magenta]{'(global) Global':<{cell_width}}[/magenta]"]

    columns = 4
    site_rows = [" ".join(site_entries[i : i + columns]) for i in range(0, len(site_entries), columns)]
    for row in site_rows:
        console.print(row)

    console.print()
    return msg.ask("[cyan]Insert site index[/cyan]", choices=choice_keys, default="0", show_choices=False, show_default=True)


def get_logs_directory() -> str:
    """Get the logs directory path."""
    app_base_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    logs_dir = Path(os.path.join(app_base_path, ".cache", "logs"))
    return str(logs_dir)


def _extract_version(text: str) -> str:
    """Pull a version-like token (e.g. 6.1.1, v80.0, 1.6.0.0) out of CLI output."""
    lines = text.splitlines()
    for line in lines:
        if "version" in line.lower():
            m = re.search(r"v?(\d+(?:\.\d+){1,3})", line)
            if m:
                return m.group(1)

    m = re.search(r"v?(\d+(?:\.\d+){1,3})", text)
    return m.group(1) if m else ""


def _probe_binary_version(dep_name: str, path: str) -> str:
    """Best-effort version string for an external binary; '' if it cannot be determined."""
    if not path:
        return ""

    try:
        if dep_name == "Velora":
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5)
            raw = (out.stdout or out.stderr).strip()
            first = raw.splitlines()[0] if raw else ""
            try:
                return str(json.loads(first).get("version", "")) or _extract_version(raw)
            except Exception:
                return _extract_version(raw)

        flags = _VERSION_FLAGS.get(dep_name, ["--version"])
        out = subprocess.run([path, *flags], capture_output=True, text=True, timeout=5)
        return _extract_version(f"{out.stdout}\n{out.stderr}")
    except Exception:
        return ""


def show_dependencies(search_functions):
    """Show all dependency paths: config files, services, and external binaries."""
    console.print(f"  [yellow]Config:[/] [white]{config_manager.config_file_path}[/]")
    console.print(f"  [yellow]Login:[/]  [white]{config_manager.login_file_path}[/]")
    console.print(f"  [yellow]Logs:[/]   [white]{get_logs_directory()}[/]")
    console.print(f"  [yellow]Binary:[/] [white]{binary_paths.get_binary_directory()}[/]")
    console.print()

    from VibraVid.setup.checker import (
        check_deno,
        check_dovi_tool,
        check_ffmpeg,
        check_flux,
        check_mkvmerge,
        check_mkvpropedit,
        check_velora,
        check_yt_dlp,
    )
    from VibraVid.setup.device_install import check_device_prd_path, check_device_wvd_path
    ffmpeg_path, ffprobe_path = check_ffmpeg(download=False)

    console.print("[bold cyan]External Dependencies:")
    deps = {
        "FFmpeg": ffmpeg_path,
        "FFprobe": ffprobe_path,
        "flux": check_flux(download=False),
        "dovi_tool": check_dovi_tool(download=False),
        "mkvmerge": check_mkvmerge(download=False),
        "mkvpropedit": check_mkvpropedit(download=False),
        "Velora": check_velora(download=False),
        "yt-dlp": check_yt_dlp(download=False),
        "deno": check_deno(download=False),
    }

    for dep_name, dep_path in deps.items():
        status = "[green]OK[/]" if dep_path else "[red]NO[/]"
        path_display = dep_path if dep_path else "[red]Not found[/]"
        version = _probe_binary_version(dep_name, dep_path) if dep_path else ""
        version_display = f" [green](v{version})[/]" if version else ""
        console.print(f"  {status} [yellow]{dep_name}:[/]{version_display} [white]{path_display}[/]")
    console.print()

    console.print("[bold cyan]DRM Device Files:[/]")
    drm_devices = {
        "Widevine": check_device_wvd_path(),
        "PlayReady": check_device_prd_path(),
    }
    for device_name, device_path in drm_devices.items():
        status = "[green]OK[/]" if device_path else "[red]NO[/]"
        path_display = device_path if device_path else "[red]Not found[/]"
        console.print(f"  {status} [yellow]{device_name}:[/] [white]{path_display}[/]")


def _report_cdm_settings() -> None:
    """Warn now about broken ``cdm`` settings in login.toml / config.toml, instead of when the keys are first needed (a bad ``--cdm`` already stopped the run in the RunPlan check)."""
    for problem in validate_cdm_settings(context_tracker.cdm_override):
        if f"in {CLI_ORIGIN}" in problem:
            continue
        logger.warning(problem)
        console.print(f"[yellow]{problem}")


def main():
    try:
        argv = sys.argv[1:]
        search_functions = load_search_functions()
        prescanned_site = _prescan_site_arg(argv)
        help_requested = _has_help_flag(argv)
        if prescanned_site and not help_requested:
            _apply_config_options_early(argv)
        site_module = _resolve_site_module(prescanned_site, search_functions) if prescanned_site else None

        # `-i X --help`: show ONLY that site's own options, skip the generic dump entirely.
        if help_requested and site_module is not None and callable(getattr(site_module, "register_cli_args", None)):
            _print_site_only_help(prescanned_site, site_module)

        # Plain `--help` (no -i, or a site with nothing site-specific to show): the usual
        # generic parser, plus every other site's options aggregated so they're discoverable.
        extra_site_modules = None
        if help_requested and site_module is None:
            extra_site_modules = []
            for func in search_functions.values():
                if not func.has_cli_args:
                    continue
                try:
                    extra_site_modules.append(func.get_module())
                except Exception:
                    logger.debug(f"Could not load site module '{func.module_name}' to list its CLI options for --help", exc_info=True,)

        parser, site_option_dests = setup_argument_parser(
            search_functions, site_module=site_module, extra_site_modules=extra_site_modules
        )
        if any(a == "--server" or a.startswith("--server=") for a in argv):
            from VibraVid.remote.cli import add_remote_site_options
            add_remote_site_options(parser, argv, prescanned_site)  # --url, --store... of a service that lives on the server
            
        args = parser.parse_args()
        setup_logger(no_log=getattr(args, "no_log", False))
        context_tracker.hide_manifest_info = getattr(args, "no_manifest_info", False)

        if args.check_update:
            info = check_for_updates(force=True)
            if info["error"]:
                console.print(f"[yellow]Update check unavailable: {info['error']}[/]")
            elif not info["available"]:
                console.print(f"[green]VibraVid is up to date ({info['current']}).[/]")
            else:
                _show_update_notice(info)
            return

        if getattr(args, "vpn_list", False):
            from VibraVid.vpn import print_nodes

            sys.exit(0 if print_nodes() else 1)

        # A service's own account check (e.g. -i dazn --check email:password): defined by the site module itself, run and exit before
        # anything else needs to start (ffmpeg checks, auto-update, interactive menu).
        check_value = getattr(args, "check", None)
        if check_value and site_module is not None:
            check_fn = getattr(site_module, "check_account", None)
            if callable(check_fn):
                sys.exit(0 if check_fn(check_value) else 1)

        if not args.skip_update_check and auto_check_enabled() and sys.stdin.isatty() and sys.stdout.isatty() and not getattr(args, "tui", False):
            _startup_prefetch.start_update_check()

        if getattr(args, "tui", False):
            _startup_prefetch.start_vault_warm()
            from VibraVid.tui.app import main as tui_main

            tui_main()
            return

        if hasattr(args, "dep") and args.dep:
            show_dependencies(search_functions)
            return

        if getattr(args, "vault_import", None):
            from VibraVid.utils.vault.importer import run_cli

            sys.exit(run_cli(args.vault_import, getattr(args, "meta_site", None), args.vault_import_all, args.vault_import_dry_run))

        clear_error = clear_args_error(args)
        if clear_error:
            console.print(f"[red]{clear_error}")
            return

        if handle_queue_dispatch(args, argv):
            return

        # Initialize
        _initialize_paths()

        # Check critical dependencies before proceeding
        ffmpeg_path = get_ffmpeg_path()
        ffprobe_path = get_ffprobe_path()
        if not ffmpeg_path or not ffprobe_path:
            missing_tools = []
            if not ffmpeg_path:
                missing_tools.append("FFmpeg")
            if not ffprobe_path:
                missing_tools.append("FFprobe")

            console.print(f"[red]Missing required dependency: {', '.join(missing_tools)}.[/red]")
            logger.error(f"Missing required dependency: {missing_tools}")
            raise SystemExit(1)

        if not (args.binary_update or args.update):
            maybe_auto_update_binaries()

        # Execute pre-run hooks with context from post-download if available, otherwise with empty context
        execute_hooks("pre_run")
        start_message(False, spacer=False)
        _startup_prefetch.start_vault_warm()

        # Attempt git update but continue even if it fails (e.g., no network, git not available)
        try:
            git_update()
        except Exception as e:
            logger.error(f"Error during git update: {e!s}")
            console.log(f"[red]Error loading github: {e!s}")

        # Handle auto-update
        if args.update:
            console.print("\n[cyan]  AUTO-UPDATE MODE")
            logger.info("User initiated auto-update via command line.")
            success = binary_update()

            if success:
                console.print("\n[green]Update process initiated successfully!")
            else:
                console.print("\n[yellow]Update was not performed")
            return

        # Handle third-party binaries update (FFmpeg, flux, MKVToolNix, Velora)
        if args.binary_update:
            from VibraVid.utils.upload.update import check_all_binaries_update
            results = check_all_binaries_update()
            console.print(f"\n[cyan]Binary update for: [red]{', '.join(results.keys())}")
            for tool, result in results.items():
                style = "green" if result.get("success") else "red"
                console.print(f"[{style}]{tool}: {result.get('message')}")
            return

        # This run's download options, checked all at once and applied for this run only (never saved)
        try:
            apply_config_updates(args)
        except RunPlanError as exc:
            for line in exc.errors:
                console.print(f"[red]{line}")
            logger.error(f"Invalid options: {exc}")
            sys.exit(1)

        # Propagate CLI download limits to the service flow
        apply_limits(args)
        _report_cdm_settings()
        site_module_name = site_module.__name__.rsplit(".", 1)[-1] if site_module is not None else None
        context_tracker.site_options = build_site_options(args, parser, site_option_dests, site_module_name)

        # ── Direct download (--down / --import) — handled before interactive site selection ──
        import_handled, import_ok = handle_import(args)
        if import_handled:
            sys.exit(0 if import_ok else 1)

        down_handled, down_ok = handle_direct_download(args)
        if down_handled:
            sys.exit(0 if down_ok else 1)

        # ── Remote server (--server): resolve there, download here
        from VibraVid.remote.cli import handle_remote_download

        remote_handled, remote_ok = handle_remote_download(args)
        if remote_handled:
            sys.exit(0 if remote_ok else 1)

        # ── --login / --logout of the -i service (with --server they ran there, above)
        login_ok = handle_service_login(args, site_module_name)
        if login_ok is not None:
            sys.exit(0 if login_ok else 1)

        # If we reach this point, we're in interactive mode (either normal or with -i specified)
        close_console_flag = None
        if hasattr(args, "close_console") and args.close_console is not None:
            close_console_flag = args.close_console.lower() == "true"
        if close_console_flag is None:
            close_console_flag = config_manager.config.get_bool("DEFAULT", "close_console")

        # Build selections dictionary from season/episode/year arguments
        selections = None
        if args.season is not None or args.episode is not None or args.year is not None:
            logger.info(f"Building selections from command line arguments: season={args.season}, episode={args.episode}, year={args.year}")
            selections = {}
            if args.season is not None:
                selections["season"] = args.season
            if args.episode is not None:
                selections["episode"] = args.episode
            if args.year is not None:
                selections["year"] = args.year

        if getattr(args, "global_search", False):
            call_global_search(args.search)
            return

        input_to_function, choice_labels, module_name_to_function = build_function_mappings(search_functions)
        if handle_direct_site_selection(args, input_to_function, module_name_to_function, args.search, selections):
            equivalent_command_builder.log_equivalent_command(args, parser, context_tracker, site_option_dests)
            return

        update_info = _startup_prefetch.collect("update", timeout=1)
        if update_info is not None:
            _show_update_notice(update_info)

        if not close_console_flag:
            while True:
                category = get_user_site_selection(args, choice_labels)

                if category == "global":
                    logger.info("User selected global search from interactive menu.")
                    call_global_search(args.search)

                if category in input_to_function:
                    logger.info(f"User selected site '{category}' from interactive menu.")
                    context_tracker.cli_site = category
                    _apply_interactive_site_options(input_to_function[category].module_name, site_module_name)
                    run_function(input_to_function[category], search_terms=args.search, selections=selections)
                    equivalent_command_builder.log_equivalent_command(args, parser, context_tracker, site_option_dests)

                user_response = msg.ask("\n[cyan]Do you want to perform another search? (y/n)", choices=["y", "n"], default="n")
                if user_response.lower() != "y":
                    break

            force_exit()

        else:
            category = get_user_site_selection(args, choice_labels)

            if category == "global":
                call_global_search(args.search)

            if category in input_to_function:
                context_tracker.cli_site = category
                _apply_interactive_site_options(input_to_function[category].module_name, site_module_name)
                run_function(input_to_function[category], search_terms=args.search, selections=selections)
                equivalent_command_builder.log_equivalent_command(args, parser, context_tracker, site_option_dests)

            force_exit()

    finally:
        log_file_path = get_log_file_path()
        if log_file_path:
            console.print(f"\n[dim]Log: {log_file_path}[/dim]")

        for export_path in get_written_exports():
            console.print(f"[dim]Exported: {export_path}[/dim]")

        logger.info("Script execution completed.")
        execute_hooks("post_run", context=get_last_hook_context("post_download") or get_last_hook_context("post_run"))
