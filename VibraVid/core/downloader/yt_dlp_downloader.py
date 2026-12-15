# 09.09.26

import json
import logging
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from VibraVid.core.downloader._media_tokens import MEDIA_PLACEHOLDERS, resolve_media_tokens, strip_media_tokens
from VibraVid.core.muxing.helper.video import get_media_metadata
from VibraVid.core.ui.bar_manager import DownloadBarManager
from VibraVid.core.ui.outcome import FILE_EXISTS, report_skipped
from VibraVid.core.ui.tracker import context_tracker, download_tracker
from VibraVid.setup import get_yt_dlp_path
from VibraVid.utils.http_client import get_proxy_url
from VibraVid.vpn import VpnError

logger = logging.getLogger(__name__)
console = Console()

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_COOKIES_FROM_BROWSER_ENV = "VIBRAVID_YTDLP_COOKIES_FROM_BROWSER"
_COOKIES_FILE_ENV = "VIBRAVID_YTDLP_COOKIEFILE"


def _cookie_args(cookies_from_browser: str | None = None, cookies_file: str | None = None) -> list[str]:
    """Build yt-dlp's cookie flags, falling back to the VIBRAVID_YTDLP_* environment variables."""
    browser = cookies_from_browser or os.environ.get(_COOKIES_FROM_BROWSER_ENV)
    cookie_file = cookies_file or os.environ.get(_COOKIES_FILE_ENV)

    args: list[str] = []
    if browser:
        args.extend(["--cookies-from-browser", browser])
    if cookie_file:
        args.extend(["--cookies", cookie_file])
    return args


class YTDLPDownloader:
    """Wrapper for the yt-dlp binary."""

    def __init__(
        self,
        url: str,
        output_dir: str,
        filename: str | None = None,
        headers: dict | None = None,
        cookies: dict | None = None,
        cookies_from_browser: str | None = None,
        cookies_file: str | None = None,
        proxy: str | None = None,
        format_spec: str | None = None,
        subtitle_langs: list[str] | None = None,
        write_subs: bool = False,
        write_auto_subs: bool = False,
        list_formats: bool = False,
        interactive_format: bool = False,
        extract_audio: bool = False,
        audio_format: str | None = None,
        audio_quality: str | None = None,
        playlist_end: int | None = None,
        extractor_args: list[str] | None = None,
        download_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.url = url
        self.output_dir = Path(output_dir)
        self._name_template = filename
        self.filename = strip_media_tokens(f"{filename}.tmp")[: -len(".tmp")] if filename else filename
        self.headers = headers or {}
        self.cookies = cookies
        self.cookies_from_browser = cookies_from_browser or os.environ.get(_COOKIES_FROM_BROWSER_ENV)
        self.cookies_file = cookies_file or os.environ.get(_COOKIES_FILE_ENV)
        self.proxy = proxy
        self.format_spec = format_spec or "bestvideo+bestaudio/best"
        self.subtitle_langs = subtitle_langs or []
        self.write_subs = write_subs
        self.write_auto_subs = write_auto_subs
        self.list_formats = list_formats
        self.interactive_format = interactive_format
        self.extract_audio = extract_audio
        self.audio_format = audio_format
        self.audio_quality = audio_quality
        self.playlist_end = playlist_end
        self.extractor_args = extractor_args or []
        self.download_id = download_id or context_tracker.download_id
        if self.download_id is None and context_tracker.is_gui:
            self.download_id = str(uuid.uuid4())
        self._tracking_started = False
        self.extra_args = kwargs
        self._yt_dlp_last_pct: dict[str, float] = {}
        self._yt_dlp_speed_hist: list[float] = []

    @classmethod
    def extract_info(
        cls,
        target: str,
        timeout: int = 60,
        cookies_from_browser: str | None = None,
        cookies_file: str | None = None,
        extractor_args: list[str] | None = None,
        playlist_end: int | None = None,
    ) -> dict | None:
        """Metadata of a URL or ``ytsearchN:query`` as yt-dlp's single JSON object, or None on failure.

        Flat: playlist/search entries are listed (id, title, uploader, duration, ...) without resolving each video; *playlist_end* stops after that many (a channel can have thousands).
        """
        yt_dlp = get_yt_dlp_path()
        cmd = [yt_dlp, "--flat-playlist", "--dump-single-json", "--no-warnings"]
        if not yt_dlp:
            logger.error("yt-dlp binary not found")
            console.print("[red]yt-dlp binary not found. Run with --binary-update or --dep to check.")
            return None

        try:
            proxy = get_proxy_url("scrap")
        except VpnError as exc:  # never a direct request when the VPN is asked for
            logger.error(f"yt-dlp info not run for {target!r}: {exc}")
            console.print(f"[red]{escape(str(exc))}")
            return None

        if proxy:
            cmd.extend(["--proxy", proxy])
        if playlist_end:
            cmd.extend(["--playlist-end", str(int(playlist_end))])
        cmd.extend(_cookie_args(cookies_from_browser, cookies_file))
        for extractor_arg in extractor_args or []:
            cmd.extend(["--extractor-args", extractor_arg])
        cmd.append(target)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error(f"yt-dlp info failed for {target!r}: {exc}")
            return None

        if proc.returncode != 0:
            logger.error(f"yt-dlp info exited {proc.returncode} for {target!r}: {proc.stderr.strip()[-300:]}")
            return None

        try:
            return json.loads(proc.stdout)
        except ValueError:
            logger.error(f"yt-dlp info returned invalid JSON for {target!r}")
            return None

    def start(self) -> tuple[Path | None, bool, str | None]:
        from VibraVid.remote.capture import reject_if_capturing

        rejected = reject_if_capturing("yt-dlp")
        if rejected:
            return None, True, rejected

        yt_dlp = get_yt_dlp_path()
        if not yt_dlp:
            return None, False, "yt-dlp binary not found. Run with --binary-update or --dep to check."

        try:
            proxy = self.proxy or get_proxy_url()
        except VpnError as exc:  # never a direct download when the VPN is asked for
            return None, False, str(exc)

        self.output_dir.mkdir(parents=True, exist_ok=True)
        files_before = set(self._list_downloaded_files())

        # Check if file already exists
        if self.filename:
            existing_files = [
                file_path
                for file_path in files_before
                if file_path.stem == self.filename
            ]
            if existing_files:
                report_skipped(FILE_EXISTS, existing_files[0])
                return existing_files[0], False, None

        cmd = [yt_dlp]
        if self.list_formats or self.interactive_format:
            cmd.extend(["--quiet", "--list-formats"])
            if self.format_spec and self.format_spec != "bestvideo+bestaudio/best":
                cmd.extend(["-f", self.format_spec])
        else:
            if self.filename:
                out_template = f"{str(self.output_dir / self.filename).replace('%', '%%')}.%(ext)s"
            else:
                out_template = f"{str(self.output_dir).replace('%', '%%')}{os.sep}%(title)s.%(ext)s"
            cmd.extend([
                "-o",
                out_template,
                "-f",
                self.format_spec,
                "--no-warnings",
                "--progress",
                "--newline",
            ])

        if self.extract_audio:
            cmd.append("--extract-audio")
        if self.audio_format:
            cmd.extend(["--audio-format", self.audio_format])
        if self.audio_quality:
            cmd.extend(["--audio-quality", self.audio_quality])
        if self.playlist_end is not None:
            cmd.extend(["--playlist-end", str(self.playlist_end)])

        for k, v in self.headers.items():
            cmd.extend(["--add-header", f"{k}:{v}"])

        if self.cookies:
            cookie_str = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            cmd.extend(["--add-header", f"Cookie:{cookie_str}"])

        cmd.extend(_cookie_args(self.cookies_from_browser, self.cookies_file))

        for extractor_arg in self.extractor_args:
            cmd.extend(["--extractor-args", extractor_arg])

        if proxy:
            cmd.extend(["--proxy", proxy])

        if self.write_subs and self.subtitle_langs:
            cmd.extend(["--write-subs", "--sub-langs", ",".join(self.subtitle_langs)])
        if self.write_auto_subs:
            cmd.extend(["--write-auto-subs", "--sub-langs", ",".join(self.subtitle_langs or ["all"])])

        env = os.environ.copy()
        deno = self.extra_args.pop("deno_path", None)
        if deno:
            env["PATH"] = os.pathsep.join([str(Path(deno).parent), env.get("PATH", "")])

        for k, v in self.extra_args.items():
            if v is True:
                cmd.append(f"--{k.replace('_', '-')}")
            elif v not in (False, None, ""):
                cmd.extend([f"--{k.replace('_', '-')}", str(v)])

        cmd.append(self.url)
        logger.info(f"Running yt-dlp: {' '.join(cmd)}")

        if self.download_id and not (self.list_formats or self.interactive_format):
            output_path = str(self.output_dir / self.filename) if self.filename else str(self.output_dir)
            download_tracker.start_download(
                self.download_id,
                context_tracker.title or self.filename or self.url,
                context_tracker.site_name or "yt-dlp",
                context_tracker.media_type,
                path=output_path,
            )
            download_tracker.update_status(self.download_id, "Downloading ...")
            self._tracking_started = True

        output_lines: list[str] = []
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )
            if self.download_id and self._tracking_started:
                download_tracker.register_process(self.download_id, process)

            if not (self.list_formats or self.interactive_format):
                with DownloadBarManager(self.download_id) as bar_manager:
                    if process.stdout is not None:
                        for line in process.stdout:
                            output_lines.append(line.rstrip())
                            self._handle_progress_line(bar_manager, line)
                    process.wait(timeout=3600)
                    bar_manager.finish_all_tasks()
            else:
                if process.stdout is not None:
                    for line in process.stdout:
                        output_lines.append(line.rstrip())
                process.wait(timeout=3600)

            if process.returncode != 0:
                error = "\n".join(output_lines[-20:]).strip() or f"Exit code {process.returncode}"
                logger.error(f"yt-dlp failed: {error}")
                stopped = bool(self.download_id and download_tracker.is_stopped(self.download_id))
                self._complete_tracking(
                    success=False,
                    error="cancelled" if stopped else error,
                )
                return None, stopped, error

            if self.list_formats or self.interactive_format:
                self._print_formats(output_lines)
                if self.interactive_format:
                    try:
                        console.print("[purple]Select format ID to download[/purple]", end="")
                        console.print("(blank = Best, q = exit): ", style="green", end="")
                        choice = input("").strip()
                    except EOFError:
                        choice = ""
                    if choice.lower() in ("q", "exit", "quit"):
                        return None, True, "Interactive format selection cancelled"
                    if choice:
                        self.format_spec = choice
                    self.list_formats = False
                    self.interactive_format = False
                    return self.start()
                return None, False, None

            downloaded = self._find_downloaded_file()
            if downloaded:
                if downloaded in files_before:
                    report_skipped(FILE_EXISTS, downloaded)
                    download_tracker.discard(self.download_id)
                    return downloaded, False, None
                downloaded = self._resolve_media_tokens(downloaded)
                self._complete_tracking(success=True, path=str(downloaded))
                return downloaded, False, None

            error = "Download completed but output file not found"
            self._complete_tracking(success=False, error=error)
            return None, False, error

        except subprocess.TimeoutExpired:
            process.kill()
            self._complete_tracking(success=False, error="Download timed out")
            return None, True, "Download timed out"
        except KeyboardInterrupt:
            self._complete_tracking(success=False, error="cancelled")
            return None, True, "Cancelled by user"
        except Exception as exc:
            logger.exception(f"yt-dlp execution failed: {exc}")
            self._complete_tracking(success=False, error=str(exc))
            return None, False, str(exc)

    def _complete_tracking(self, *, success: bool, path: str | None = None, error: str | None = None) -> None:
        if self._tracking_started and self.download_id:
            download_tracker.complete_download(self.download_id, success=success, path=path, error=error)
            self._tracking_started = False

    def _resolve_media_tokens(self, downloaded: Path) -> Path:
        """Probe the finished file and rename it so quality/codec/language tokens of the name template are filled."""
        template = self._name_template
        if not template or not any(placeholder in template for placeholder in MEDIA_PLACEHOLDERS):
            return downloaded

        try:
            new_path = downloaded.with_name(resolve_media_tokens(template, get_media_metadata(str(downloaded))) + downloaded.suffix)
            if new_path != downloaded:
                os.replace(downloaded, new_path)
                logger.info(f"Dynamic rename applied: {new_path}")
            return new_path
        except Exception as exc:
            console.print(f"[yellow]Warning: Dynamic rename failed: {exc}")
            return downloaded

    def _handle_progress_line(self, bar_manager: DownloadBarManager, line: str) -> None:
        """Translate yt-dlp's progress output into VibraVid progress metrics."""
        cleaned = _ANSI_ESCAPE.sub("", line)
        pct_match = re.search(r"(?P<pct>\d+(?:\.\d+)?)%", cleaned)
        if not pct_match:
            return

        after_pct = cleaned[pct_match.end():]
        total = ""
        speed = ""
        total_match = re.search(r"\s+of\s+(\S+)", after_pct)
        if not total_match:
            total_match = re.search(r"\s+(~\S+)", after_pct)
        speed_match = re.search(r"\s+at\s+(\S+)", after_pct)
        if total_match:
            total = total_match.group(1)
        if speed_match:
            raw = speed_match.group(1)
            m = re.match(r"([\d.]+)\s*([KMGT]?i?B)", raw)
            if m:
                val = float(m.group(1))
                self._yt_dlp_speed_hist.append(val)
                if len(self._yt_dlp_speed_hist) > 20:
                    self._yt_dlp_speed_hist.pop(0)
                speed = f"{sum(self._yt_dlp_speed_hist) / len(self._yt_dlp_speed_hist):.2f}{m.group(2)}/s"
            else:
                speed = raw

        pct = float(pct_match.group("pct"))

        task_key = "yt_dlp"
        last_pct = self._yt_dlp_last_pct.get("yt_dlp")
        if last_pct is not None and pct < last_pct:
            self._yt_dlp_last_pct["yt_dlp"] = 0.0
        self._yt_dlp_last_pct["yt_dlp"] = pct

        bar_manager.handle_progress_line(
            {
                "task_key": task_key,
                "label": "yt-dlp",
                "pct": pct,
                "speed": speed,
                "size": total,
            }
        )

    def _print_formats(self, output_lines: list[str]) -> None:
        """Show a compact, project-style yt-dlp format list."""
        relevant: list[str] = []
        for line in output_lines:
            stripped = line.strip()
            if not stripped:
                continue
            lowered = stripped.lower()
            if lowered.startswith(("[youtube]", "[info]", "[download]")):
                continue
            if "available formats" in lowered or "format code" in lowered:
                relevant.append(stripped)
                continue
            if "|" in stripped or re.match(r"^\d+\s+", stripped):
                relevant.append(stripped)

        if not relevant:
            for line in output_lines:
                stripped = line.strip()
                if stripped and not stripped.startswith("["):
                    relevant.append(stripped)

        if not relevant:
            return

        console.print("[bold green]Available formats[/bold green]")
        for line in relevant[:80]:
            print(f"  {_ANSI_ESCAPE.sub('', line)}")

    def _list_downloaded_files(self) -> list[Path]:
        """Return completed media files while excluding sidecar files."""
        ignored_suffixes = {
            ".part", ".ytdl", ".temp", ".vtt", ".srt", ".ass",
            ".lrc", ".json", ".description",
        }
        return [
            file_path
            for file_path in self.output_dir.iterdir()
            if file_path.is_file() and file_path.suffix.lower() not in ignored_suffixes
        ]

    def _find_downloaded_file(self) -> Path | None:
        """Find the downloaded file in the output_dir."""
        if self.filename:
            candidates = [
                file_path
                for file_path in self._list_downloaded_files()
                if file_path.stem == self.filename
            ]
        else:
            candidates = self._list_downloaded_files()
        if not candidates:
            return None

        return max(candidates, key=lambda p: p.stat().st_size)