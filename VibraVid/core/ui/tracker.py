# 23-01-26

import json
import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


class SingletonMeta(type):
    _instances = {}
    _lock = threading.Lock()

    def __call__(cls, *args, **kwargs):
        with cls._lock:
            if cls not in cls._instances:
                cls._instances[cls] = super().__call__(*args, **kwargs)
            return cls._instances[cls]


class DownloadTracker(metaclass=SingletonMeta):
    def __init__(self):
        if not hasattr(self, "_initialized"):
            self._initialized = True
            self._init_tracker()

    def _init_tracker(self):
        self.downloads: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []
        self.stop_events: dict[str, threading.Event] = {}
        self.cancelled_downloads: set[str] = set()
        self.active_processes: dict[str, list[any]] = {}
        self.stale_timeout_seconds = 30 * 60
        self._lock = threading.Lock()
        self._history_retry_at = 0.0
        self._history_loaded = False
        self._load_persisted_history()

    def _django_enabled(self) -> bool:
        return bool(os.environ.get("DJANGO_SETTINGS_MODULE"))

    def _django_apps_ready(self) -> bool:
        if not self._django_enabled():
            return False
        try:
            from django.apps import apps
            return apps.ready
        except Exception:
            return False

    def _get_history_model(self):
        if not self._django_apps_ready():
            return None
        try:
            from django.apps import apps
            return apps.get_model("searchapp", "DownloadHistory")
        except Exception as exc:
            logger.warning(f"Unable to load Django download history model: {exc}")
            return None

    def _history_file_path(self) -> str:
        from VibraVid.utils import config_manager
        name = "history_gui.json" if self._django_enabled() else "history.json"
        return os.path.join(config_manager.base_path, ".cache", name)

    def _load_persisted_history(self) -> None:
        if self._history_loaded or time.monotonic() < self._history_retry_at:
            return
        if self._django_enabled() and not self._django_apps_ready():
            return

        payloads = []
        database_loaded = False
        model = self._get_history_model()
        if model is not None:
            try:
                rows = list(model.objects.order_by("-created_at")[:50])
                for row in reversed(rows):
                    try:
                        payloads.append(json.loads(row.payload))
                    except (ValueError, TypeError) as exc:
                        logger.warning(f"Unable to decode history entry {row.download_id}: {exc}")
                database_loaded = True
            except Exception as exc:
                self._history_retry_at = time.monotonic() + 30
                logger.warning(f"Unable to load SQLite history; using JSON fallback: {exc}")

        # Include fallback entries even after SQLite recovers, without losing
        # downloads completed in memory while the database was unavailable.
        try:
            with open(self._history_file_path(), encoding="utf-8") as fh:
                entries = json.load(fh)
            if isinstance(entries, list):
                payloads.extend(item for item in entries if isinstance(item, dict))
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning(f"Unable to load history JSON fallback: {exc}")

        payloads.extend(self.history)
        unique = {}
        for item in payloads:
            key = (item.get("id"), item.get("start_time"), item.get("end_time"))
            unique[key] = item
        self.history = sorted(unique.values(), key=lambda item: item.get("end_time") or item.get("start_time") or 0)[-50:]
        self._history_loaded = database_loaded or not self._django_enabled()

    def _ensure_persisted_history_loaded(self) -> None:
        if not self._history_loaded:
            self._load_persisted_history()

    def _persist_history_entry(self, entry: dict[str, Any]) -> None:
        model = self._get_history_model()
        if model is not None:
            try:
                model.objects.create(download_id=str(entry.get("id") or ""), payload=json.dumps(entry))
                return
            except Exception as exc:
                logger.warning(f"Unable to save history to SQLite; using JSON fallback: {exc}")

        try:
            path = self._history_file_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # Replace atomically so readers never see a partially written file.
            temporary_path = path + ".tmp"
            with open(temporary_path, "w", encoding="utf-8") as fh:
                json.dump(self.history[-50:], fh, indent=2)
            os.replace(temporary_path, path)
        except Exception as exc:
            logger.warning(f"Unable to save history JSON fallback: {exc}")

    def start_download(
        self, download_id: str, title: str, site: str, media_type: str = "Film", path: str = None, poster: str = None
    ):
        hook_context = None
        poster = poster if poster is not None else context_tracker.poster_url
        callback = context_tracker.is_cancelled_callback
        if context_tracker.outcome is not None:
            context_tracker.outcome.started.add(download_id)
        with self._lock:
            self._ensure_persisted_history_loaded()
            cancelled = download_id in self.cancelled_downloads or bool(callback and callback(download_id))
            self.stop_events[download_id] = threading.Event()
            if cancelled:
                self.stop_events[download_id].set()
            self.active_processes[download_id] = []
            self.downloads[download_id] = {
                "id": download_id,
                "title": title,
                "season": context_tracker.season,
                "episode": context_tracker.episode,
                "site": site,
                "type": media_type,
                "status": "cancelling..." if cancelled else "starting",
                "path": path,
                "poster": poster,
                "progress": 0,
                "speed": "0B/s",
                "size": "0B/0B",
                "segments": "0/0",
                "quality": "",
                "language": "",
                "selected_tracks": [],
                "start_time": time.time(),
                "last_update": time.time(),
                "tasks": {},  # For multi-stream downloads (video, audio, etc)
                "cli_search": context_tracker.cli_search,
                "cli_item": context_tracker.cli_item,
                "jellyfin": context_tracker.strm is not None,
            }
            hook_context = {
                "download_id": download_id,
                "download_title": title,
                "download_site": site,
                "download_media_type": media_type,
                "download_status": "starting",
                "download_path": path,
                "success": "",
                "download_error": "",
            }

        try:
            from VibraVid.utils.hooks import execute_hooks

            execute_hooks("pre_download", context=hook_context)
        except Exception:
            pass

    def update_progress(
        self,
        download_id: str,
        task_key: str,
        progress: float = None,
        speed: str = None,
        size: str = None,
        segments: str = None,
        status: str = None,
        label: str = None,
        display_label: str = None,
        quality: str = None,
        language: str = None,
    ):
        with self._lock:
            if download_id in self.downloads:
                dl = self.downloads[download_id]
                dl["status"] = "cancelling..." if download_id in self.cancelled_downloads else status or "downloading"
                dl["last_update"] = time.time()

                if quality:
                    dl["quality"] = quality
                if language:
                    dl["language"] = language

                # Get or create task state
                if task_key not in dl["tasks"]:
                    dl["tasks"][task_key] = {
                        "progress": 0.0,
                        "speed": "0B/s",
                        "size": "0B/0B",
                        "segments": "0/0",
                    }

                task = dl["tasks"][task_key]

                if label is not None:
                    task["label"] = label
                if display_label is not None:
                    task["display_label"] = display_label

                # Update task fields if new values are provided
                if progress is not None:
                    try:
                        task["progress"] = float(progress)
                    except (ValueError, TypeError):
                        pass

                if speed:
                    task["speed"] = speed
                if size:
                    task["size"] = size
                if segments:
                    task["segments"] = segments

                # Update main download state based on all active tasks
                video_audio_tasks = [
                    t
                    for k, t in dl["tasks"].items()
                    if "video" in k.lower() or "audio" in k.lower() or "vid" in k.lower() or "aud" in k.lower()
                ]

                if video_audio_tasks:
                    dl["progress"] = sum(t["progress"] for t in video_audio_tasks) / len(video_audio_tasks)
                    v_task = next(
                        (t for k, t in dl["tasks"].items() if "video" in k.lower() or "vid" in k.lower()),
                        video_audio_tasks[0],
                    )
                    dl["speed"] = v_task["speed"]
                    dl["size"] = v_task["size"]
                    dl["segments"] = v_task["segments"]
                else:
                    dl["progress"] = task["progress"]
                    dl["speed"] = task["speed"]
                    dl["size"] = task["size"]
                    dl["segments"] = task["segments"]

    def update_metadata(self, download_id: str, *, quality: str = None, language: str = None):
        """Publish selected stream metadata without adding a progress task."""
        with self._lock:
            dl = self.downloads.get(download_id)
            if dl is not None:
                if quality:
                    dl["quality"] = quality
                if language:
                    dl["language"] = language

    def update_selected_tracks(self, download_id: str, streams) -> None:
        """Publish only selected track metadata for active jobs and persisted history."""
        from VibraVid.core.ui.manual_tracks import selected_track_metadata

        tracks = selected_track_metadata(streams)
        with self._lock:
            dl = self.downloads.get(download_id)
            if dl is not None:
                dl["selected_tracks"] = tracks

    def update_status(self, download_id: str, status: str):
        with self._lock:
            if download_id in self.downloads:
                self.downloads[download_id]["status"] = "cancelling..." if download_id in self.cancelled_downloads else status
                self.downloads[download_id]["last_update"] = time.time()

    def request_stop(self, download_id: str):
        """Latch cancellation for the whole job, including episode transitions."""
        with self._lock:
            self.cancelled_downloads.add(download_id)
            if download_id in self.stop_events:
                self.stop_events[download_id].set()
            if download_id in self.downloads:
                self.downloads[download_id]["status"] = "cancelling..."
            processes = list(self.active_processes.get(download_id, []))
        # Process termination can block; never hold the tracker lock while doing it.
        for proc in processes:
            try:
                if hasattr(proc, "terminate"):
                    proc.terminate()
                elif hasattr(proc, "cancel"):
                    proc.cancel()
            except Exception:
                pass

    def register_process(self, download_id: str, process: Any) -> None:
        """Register a child process so a stop request can terminate it."""
        with self._lock:
            if download_id in self.active_processes:
                self.active_processes[download_id].append(process)
                should_stop = download_id in self.cancelled_downloads
            else:
                should_stop = False
        if should_stop:
            process.terminate()

    def is_stopped(self, download_id: str) -> bool:
        with self._lock:
            event = self.stop_events.get(download_id)
            return download_id in self.cancelled_downloads or bool(event and event.is_set())

    def clear_stop_request(self, download_id: str) -> None:
        """Release the cancellation only when the GUI job has fully exited."""
        with self._lock:
            self.cancelled_downloads.discard(download_id)

    def shutdown(self):
        """Shutdown all active downloads and kill their processes."""
        print("Shutting down DownloadTracker, stopping all active downloads...")
        with self._lock:
            download_ids = list(self.downloads)
        for download_id in download_ids:
            self.request_stop(download_id)
        with self._lock:

            # Kill all registered processes
            for processes in self.active_processes.values():
                for proc in processes:
                    try:
                        if hasattr(proc, "terminate"):
                            proc.terminate()
                        elif hasattr(proc, "cancel"):
                            proc.cancel()
                    except Exception:
                        pass

    def complete_download(self, download_id: str, success: bool = True, error: str = None, path: str = None):
        hook_context = None
        with self._lock:
            dl = self.downloads.pop(download_id, None)

            # Cleanup signals and processes regardless of where the final state is stored.
            self.stop_events.pop(download_id, None)
            self.active_processes.pop(download_id, None)

            found_in_history = False
            if dl is None:
                # Recovery path: if a long-running download was temporarily marked timed_out,
                # allow final completion to overwrite that provisional state.
                for item in reversed(self.history):
                    if item.get("id") == download_id:
                        if item.get("status") != "timed_out":
                            return
                        dl = item
                        found_in_history = True
                        break

            if dl is None:
                return

            dl["status"] = "completed" if success else "failed"
            if error == "cancelled":
                dl["status"] = "cancelled"

            dl["end_time"] = time.time()
            dl["error"] = error
            if path is not None:
                dl["path"] = path
            dl["progress"] = 100 if success else dl.get("progress", 0)

            if found_in_history:
                try:
                    self.history.remove(dl)
                except ValueError:
                    pass
            if self._django_enabled() and not self._history_loaded:
                self._load_persisted_history()
            self.history.append(dl)

            hook_context = {
                "download_id": dl.get("id"),
                "download_title": dl.get("title"),
                "download_site": dl.get("site"),
                "download_media_type": dl.get("type"),
                "download_status": dl.get("status"),
                "download_path": path or dl.get("path"),
                "success": success,
                "download_error": error or "",
            }

            if context_tracker.outcome is not None:
                context_tracker.outcome.finished.append(dl)

            # Limit history size
            if len(self.history) > 50:
                self.history.pop(0)

            self._persist_history_entry(dl)

        if hook_context:
            try:
                from VibraVid.utils.hooks import execute_hooks, remember_hook_context

                if hook_context.get("success") and hook_context.get("download_path"):
                    remember_hook_context("post_run", hook_context)
                execute_hooks("post_download", context=hook_context)
            except Exception:
                pass

    def discard(self, download_id: str) -> None:
        """Forget an open entry that will never be closed (nothing was downloaded): no history, no hooks."""
        with self._lock:
            self.downloads.pop(download_id, None)
            self.stop_events.pop(download_id, None)
            self.active_processes.pop(download_id, None)

    def record_skipped(self, download_id: str, title: str, site: str, media_type: str, reason: str, path: str | None = None) -> None:
        """Leave a history entry for a job that found nothing left to download, so it does not just vanish from the page."""
        now = time.time()
        entry = {
            "id": download_id,
            "title": title,
            "season": context_tracker.season,
            "episode": context_tracker.episode,
            "site": site,
            "type": media_type,
            "status": "skipped",
            "path": path,
            "poster": context_tracker.poster_url,
            "progress": 0,
            "start_time": now,
            "last_update": now,
            "end_time": now,
            "error": reason,
        }
        with self._lock:
            self._ensure_persisted_history_loaded()
            self.history = [*self.history, entry][-50:]
            self._persist_history_entry(entry)

    def get_active_downloads(self) -> list[dict[str, Any]]:
        with self._lock:
            # Clean up very old downloads with no tracker updates.
            now = time.time()
            timeout_seconds = int(getattr(self, "stale_timeout_seconds", 0) or 0)
            to_remove = []
            for did, dl in self.downloads.items():
                last_update = float(dl.get("last_update", now))
                stale_for = now - last_update
                if timeout_seconds > 0 and stale_for > timeout_seconds:
                    to_remove.append((did, int(stale_for)))

            for did, stale_for in to_remove:
                dl = self.downloads.pop(did)
                dl["status"] = "timed_out"
                dl["error"] = f"No tracker updates for {stale_for}s"
                dl["end_time"] = now
                self.stop_events.pop(did, None)
                self.active_processes.pop(did, None)
                self.history.append(dl)

            if len(self.history) > 50:
                self.history = self.history[-50:]

            return list(self.downloads.values())

    def get_history(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._django_enabled() and not self._history_loaded:
                self._load_persisted_history()
            return list(reversed(self.history))

    def clear_history(self):
        """Clear all download history."""
        with self._lock:
            model = self._get_history_model()
            if self._django_enabled():
                if model is None:
                    raise RuntimeError("Download history database is not ready")
                model.objects.all().delete()
                self._history_loaded = True
            path = self._history_file_path()
            if os.path.exists(path):
                os.remove(path)
            self.history.clear()


class ContextTracker:
    _global_is_gui = False

    def __init__(self):
        self.local = threading.local()

    @property
    def download_id(self):
        return getattr(self.local, "download_id", None)

    @download_id.setter
    def download_id(self, value):
        self.local.download_id = value

    @property
    def outcome(self):
        """The ``DownloadOutcome`` this thread is collecting (see ``core.ui.outcome``), or ``None``."""
        return getattr(self.local, "outcome", None)

    @outcome.setter
    def outcome(self, value):
        self.local.outcome = value

    @property
    def manual_tracks(self) -> bool:
        return bool(getattr(self.local, "manual_tracks", False))

    @manual_tracks.setter
    def manual_tracks(self, value):
        self.local.manual_tracks = bool(value)

    @property
    def defer_manual_tracks(self) -> bool:
        return bool(getattr(self.local, "defer_manual_tracks", False))

    @defer_manual_tracks.setter
    def defer_manual_tracks(self, value):
        self.local.defer_manual_tracks = bool(value)

    @property
    def manual_track_on_wait(self):
        return getattr(self.local, "manual_track_on_wait", None)

    @manual_track_on_wait.setter
    def manual_track_on_wait(self, value):
        self.local.manual_track_on_wait = value

    @property
    def manual_track_on_confirm(self):
        return getattr(self.local, "manual_track_on_confirm", None)

    @manual_track_on_confirm.setter
    def manual_track_on_confirm(self, value):
        self.local.manual_track_on_confirm = value

    @property
    def video_quality(self):
        return getattr(self.local, "video_quality", None)

    @video_quality.setter
    def video_quality(self, value):
        self.local.video_quality = value

    @property
    def extra_video(self):
        """``--extra-video`` of this run: the other qualities saved as their own files (``None``: the login.toml ``args`` of the service decide)."""
        return getattr(self.local, "extra_video", None)

    @extra_video.setter
    def extra_video(self, value):
        self.local.extra_video = value

    @property
    def media_type(self):
        return getattr(self.local, "media_type", "Film")

    @media_type.setter
    def media_type(self, value):
        self.local.media_type = value

    @property
    def site_name(self):
        return getattr(self.local, "site_name", None)

    @site_name.setter
    def site_name(self, value):
        self.local.site_name = value

    @property
    def is_gui(self):
        return getattr(self.local, "is_gui", self._global_is_gui)

    @is_gui.setter
    def is_gui(self, value):
        self.local.is_gui = value
        if value:
            ContextTracker._global_is_gui = True

    @property
    def is_cancelled_callback(self):
        return getattr(self.local, "is_cancelled_callback", None)

    @is_cancelled_callback.setter
    def is_cancelled_callback(self, value):
        self.local.is_cancelled_callback = value

    @property
    def is_parallel_cli(self):
        return getattr(self.local, "is_parallel_cli", False)

    @is_parallel_cli.setter
    def is_parallel_cli(self, value):
        self.local.is_parallel_cli = value

    @property
    def hide_manifest_info(self):
        return getattr(self.local, "hide_manifest_info", False)

    @hide_manifest_info.setter
    def hide_manifest_info(self, value):
        self.local.hide_manifest_info = value

    @property
    def title(self):
        return getattr(self.local, "title", None)

    @title.setter
    def title(self, value):
        self.local.title = value

    @property
    def season(self):
        return getattr(self.local, "season", 0)

    @season.setter
    def season(self, value):
        self.local.season = value

    @property
    def episode(self):
        return getattr(self.local, "episode", 0)

    @episode.setter
    def episode(self, value):
        self.local.episode = value

    @property
    def episode_name(self):
        return getattr(self.local, "episode_name", None)

    @episode_name.setter
    def episode_name(self, value):
        self.local.episode_name = value

    @property
    def cli_site(self):
        return getattr(self.local, "cli_site", None)

    @cli_site.setter
    def cli_site(self, value):
        self.local.cli_site = value

    @property
    def cli_search(self):
        return getattr(self.local, "cli_search", None)

    @cli_search.setter
    def cli_search(self, value):
        self.local.cli_search = value

    @property
    def cli_item(self):
        return getattr(self.local, "cli_item", None)

    @cli_item.setter
    def cli_item(self, value):
        self.local.cli_item = value

    @property
    def cli_season_selection(self):
        return getattr(self.local, "cli_season_selection", None)

    @cli_season_selection.setter
    def cli_season_selection(self, value):
        self.local.cli_season_selection = value

    @property
    def cli_episode_selection(self):
        return getattr(self.local, "cli_episode_selection", None)

    @cli_episode_selection.setter
    def cli_episode_selection(self, value):
        self.local.cli_episode_selection = value

    @property
    def audio_filter(self):
        return getattr(self.local, "audio_filter", None)

    @audio_filter.setter
    def audio_filter(self, value):
        self.local.audio_filter = value

    @property
    def output_path(self):
        return getattr(self.local, "output_path", None)

    @output_path.setter
    def output_path(self, value):
        self.local.output_path = value

    @property
    def max_segments(self):
        return getattr(self.local, "max_segments", None)

    @max_segments.setter
    def max_segments(self, value):
        self.local.max_segments = value

    @property
    def max_time(self):
        return getattr(self.local, "max_time", None)

    @max_time.setter
    def max_time(self, value):
        self.local.max_time = value

    @property
    def bypass_vault_cache(self):
        return getattr(self.local, "bypass_vault_cache", None)

    @bypass_vault_cache.setter
    def bypass_vault_cache(self, value):
        self.local.bypass_vault_cache = value

    @property
    def cdm_override(self):
        return getattr(self.local, "cdm_override", None)

    @cdm_override.setter
    def cdm_override(self, value):
        self.local.cdm_override = value

    @property
    def http_version(self):
        return getattr(self.local, "http_version", None)

    @http_version.setter
    def http_version(self, value):
        self.local.http_version = value

    @property
    def skip_decrypt(self) -> bool:
        return bool(getattr(self.local, "skip_decrypt", False))

    @skip_decrypt.setter
    def skip_decrypt(self, value):
        self.local.skip_decrypt = value

    @property
    def no_livemux(self) -> bool:
        return bool(getattr(self.local, "no_livemux", False))

    @no_livemux.setter
    def no_livemux(self, value):
        self.local.no_livemux = value

    @property
    def force_livemux(self) -> bool:
        return bool(getattr(self.local, "force_livemux", False))

    @force_livemux.setter
    def force_livemux(self, value):
        self.local.force_livemux = value

    @property
    def no_live_decrypt(self) -> bool:
        return bool(getattr(self.local, "no_live_decrypt", False))

    @no_live_decrypt.setter
    def no_live_decrypt(self, value):
        self.local.no_live_decrypt = value

    @property
    def no_concurrent(self) -> bool:
        return bool(getattr(self.local, "no_concurrent", False))

    @no_concurrent.setter
    def no_concurrent(self, value):
        self.local.no_concurrent = value

    @property
    def skip_no_match(self) -> bool:
        return bool(getattr(self.local, "skip_no_match", False))

    @skip_no_match.setter
    def skip_no_match(self, value):
        self.local.skip_no_match = value

    @property
    def strict_audio(self) -> bool:
        return bool(getattr(self.local, "strict_audio", False))

    @strict_audio.setter
    def strict_audio(self, value):
        self.local.strict_audio = value

    @property
    def log_engine_output(self):
        return getattr(self.local, "log_engine_output", None)

    @log_engine_output.setter
    def log_engine_output(self, value):
        self.local.log_engine_output = value

    @property
    def anonymize_keys(self):
        return getattr(self.local, "anonymize_keys", False)

    @anonymize_keys.setter
    def anonymize_keys(self, value):
        self.local.anonymize_keys = value

    @property
    def resolve_only(self):
        return getattr(self.local, "resolve_only", False)

    @resolve_only.setter
    def resolve_only(self, value):
        self.local.resolve_only = value

    @property
    def skip_download(self):
        return getattr(self.local, "skip_download", False)

    @skip_download.setter
    def skip_download(self, value):
        self.local.skip_download = value

    @property
    def export_file(self):
        return getattr(self.local, "export_file", None)

    @export_file.setter
    def export_file(self, value):
        self.local.export_file = value

    @property
    def export_keys(self):
        return getattr(self.local, "export_keys", None)

    @export_keys.setter
    def export_keys(self, value):
        self.local.export_keys = value

    @property
    def exporting(self) -> bool:
        """True when this run writes an export file (``--export``, ``--export-keys``) instead of downloading."""
        return self.export_file is not None or self.export_keys is not None

    @property
    def export_minimal(self):
        return getattr(self.local, "export_minimal", False)

    @export_minimal.setter
    def export_minimal(self, value):
        self.local.export_minimal = value

    @property
    def capture(self):
        return getattr(self.local, "capture", None)

    @capture.setter
    def capture(self, value):
        self.local.capture = value

    @property
    def capture_keys(self):
        return getattr(self.local, "capture_keys", None)

    @capture_keys.setter
    def capture_keys(self, value):
        self.local.capture_keys = value

    @property
    def strm(self):
        return getattr(self.local, "strm", None)

    @strm.setter
    def strm(self, value):
        self.local.strm = value

    @property
    def capture_streams(self):
        return getattr(self.local, "capture_streams", None)

    @capture_streams.setter
    def capture_streams(self, value):
        self.local.capture_streams = value

    @property
    def exact_episode(self) -> bool:
        return bool(getattr(self.local, "exact_episode", False))

    @exact_episode.setter
    def exact_episode(self, value):
        self.local.exact_episode = bool(value)

    @property
    def site_options(self):
        return getattr(self.local, "site_options", None) or {}

    @site_options.setter
    def site_options(self, value):
        self.local.site_options = value

    @property
    def chapters(self):
        return getattr(self.local, "chapters", None)

    @chapters.setter
    def chapters(self, value):
        self.local.chapters = value

    @property
    def poster_url(self):
        return getattr(self.local, "poster_url", None)

    @poster_url.setter
    def poster_url(self, value):
        self.local.poster_url = value

    @property
    def fallback_poster_url(self):
        return getattr(self.local, "fallback_poster_url", None)

    @fallback_poster_url.setter
    def fallback_poster_url(self, value):
        self.local.fallback_poster_url = value

    @property
    def series_tmdb_id(self):
        return getattr(self.local, "series_tmdb_id", None)

    @series_tmdb_id.setter
    def series_tmdb_id(self, value):
        self.local.series_tmdb_id = value

    @property
    def metadata_title(self):
        return getattr(self.local, "metadata_title", None)

    @metadata_title.setter
    def metadata_title(self, value):
        self.local.metadata_title = value

    @property
    def metadata_provider(self):
        return getattr(self.local, "metadata_provider", None)

    @metadata_provider.setter
    def metadata_provider(self, value):
        self.local.metadata_provider = value

    @property
    def metadata_id(self):
        return getattr(self.local, "metadata_id", None)

    @metadata_id.setter
    def metadata_id(self, value):
        self.local.metadata_id = value

    @property
    def sidecar_provider(self):
        return getattr(self.local, "sidecar_provider", None)

    @sidecar_provider.setter
    def sidecar_provider(self, value):
        self.local.sidecar_provider = value

    @property
    def sidecar_id(self):
        return getattr(self.local, "sidecar_id", None)

    @sidecar_id.setter
    def sidecar_id(self, value):
        self.local.sidecar_id = value

    @property
    def sidecar_media_type(self):
        return getattr(self.local, "sidecar_media_type", None)

    @sidecar_media_type.setter
    def sidecar_media_type(self, value):
        self.local.sidecar_media_type = value

    @property
    def sidecar_verify(self) -> bool:
        return bool(getattr(self.local, "sidecar_verify", False))

    @sidecar_verify.setter
    def sidecar_verify(self, value):
        self.local.sidecar_verify = bool(value)

    @property
    def should_print(self) -> bool:
        return not self.is_gui and not self.is_parallel_cli

    @property
    def download_errors(self) -> list:
        lst = getattr(self.local, "download_errors", None)
        if lst is None:
            lst = []
            self.local.download_errors = lst
        return lst

    @property
    def download_ok_count(self) -> int:
        return getattr(self.local, "download_ok_count", 0)

    def reset_download_result(self) -> None:
        self.local.download_errors = []
        self.local.download_ok_count = 0

    def report_download_error(self, message) -> None:
        if message:
            self.download_errors.append(str(message))

    def report_download_success(self) -> None:
        self.local.download_ok_count = self.download_ok_count + 1

    def __str__(self):
        return f"ContextTracker(download_id={self.download_id}, title={self.title}, site_name={self.site_name}, media_type={self.media_type}, season={self.season}, episode={self.episode}, episode_name={self.episode_name}, is_gui={self.is_gui}, is_parallel_cli={self.is_parallel_cli})"


# Global instance
download_tracker = DownloadTracker()
context_tracker = ContextTracker()
