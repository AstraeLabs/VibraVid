# 17.12.26

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table

from VibraVid.core.ui.tracker import context_tracker

from .matcher import MIN_SCORE, find_best_match
from .parser import ImportedTrack, load_tracks

console = Console()
logger = logging.getLogger(__name__)


def register_import_cli_args(group) -> list[str]:
    """Register shared Spotify/CSV batch-import flags on a service's argparse group."""
    group.add_argument(
        "--csv",
        dest="csv",
        default=None,
        metavar="PATH",
        help="Batch-download tracks from a Spotify/Exportify CSV, Spotify JSON export, or TXT list.",
    )
    group.add_argument(
        "--limit",
        dest="limit",
        type=int,
        default=0,
        metavar="N",
        help="Process only the first N rows of --csv (0 = all).",
    )
    group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Match --csv tracks without downloading.",
    )
    group.add_argument(
        "--import-log",
        dest="import_log",
        default=None,
        metavar="PATH",
        help="Optional JSON file path to save --csv match/download results.",
    )
    return ["csv", "limit", "dry_run", "import_log"]


def run_csv_import(
    source_path: str,
    *,
    service_name: str,
    search_fn: Callable[[str], list[dict[str, Any]]],
    download_fn: Callable[[dict[str, Any]], str | None],
    lookup_isrc: Callable[[str], dict[str, Any] | None] | None = None,
    dry_run: bool = False,
    limit: int = 0,
    log_path: str | None = None,
    min_score: float = MIN_SCORE,
) -> dict[str, int]:
    """Match and download tracks from a Spotify/Exportify CSV, JSON, or TXT file on any music service."""
    try:
        tracks: list[ImportedTrack] = load_tracks(source_path)
    except Exception as exc:
        console.print(f"[red]Cannot read import file {source_path!r}: {exc}")
        return {"total": 0, "ok": 0, "skipped": 0, "failed": 0}

    if limit > 0:
        tracks = tracks[:limit]

    total = len(tracks)
    if total == 0:
        console.print(f"[yellow]No tracks found in {source_path!r}.")
        return {"total": 0, "ok": 0, "skipped": 0, "failed": 0}

    console.print(
        f"\n[cyan][+][/cyan] Importing [yellow]{total}[/yellow] track(s) on [green]{service_name}[/green]"
        f"{' [dim](dry-run)[/dim]' if dry_run else ''}\n"
    )

    log_entries: list[dict[str, Any]] = []
    ok = skipped = failed = 0

    for i, track in enumerate(tracks, 1):
        artist_disp = f" - {track.artists}" if track.artists else ""
        console.print(f"[dim]({i}/{total})[/dim] [bold]{track.title}[/bold]{artist_disp}", end="  ")

        match, score = find_best_match(track, search_fn, lookup_isrc=lookup_isrc, min_score=min_score)

        log_entry: dict[str, Any] = {
            "source_title": track.title,
            "source_artists": track.artists,
            "source_album": track.album,
            "source_isrc": track.isrc,
            "matched": False,
        }

        if not match:
            console.print("[red]no match[/red]")
            skipped += 1
            log_entries.append(log_entry)
            continue

        cand_id = str(match.get("id") or "")
        cand_title = str(match.get("title") or "")
        cand_artist = str(match.get("artist") or "")
        cand_album = str(match.get("album") or "")

        log_entry.update(
            {
                "matched": True,
                "service": service_name,
                "match_id": cand_id,
                "match_title": cand_title,
                "match_artist": cand_artist,
                "match_album": cand_album,
                "score": round(score, 3),
            }
        )

        score_color = "green" if score >= 0.75 else "yellow" if score >= 0.55 else "red"
        console.print(
            f"-> [bold]{cand_title}[/bold] / {cand_artist} "
            f"[[{score_color}]score={score:.2f}[/{score_color}]] [dim]{cand_id}[/dim]"
        )

        if not dry_run:
            try:
                context_tracker.media_type = "Song"
                context_tracker.season = 0
                context_tracker.episode = 0
                context_tracker.title = cand_title
                context_tracker.site_name = service_name
                result_path = download_fn(match)
                if result_path:
                    ok += 1
                    log_entry["downloaded"] = result_path
                else:
                    console.print("   [red]FAIL download returned None[/red]")
                    context_tracker.report_download_error(f"{cand_title}: download failed")
                    failed += 1
            except Exception as exc:
                console.print(f"   [red]FAIL {exc}[/red]")
                logger.exception(f"[{service_name}] Import download error for {cand_id}")
                context_tracker.report_download_error(f"{cand_title}: {exc}")
                failed += 1
        else:
            ok += 1

        log_entries.append(log_entry)

    console.print()
    table = Table(box=box.SIMPLE_HEAVY, show_header=False)
    table.add_column("", style="dim")
    table.add_column("", justify="right")
    table.add_row("Tracks processed", str(total))
    table.add_row("Matched / downloaded" if not dry_run else "Matched", f"[green]{ok}[/green]")
    table.add_row("No match (skipped)", f"[yellow]{skipped}[/yellow]")
    if not dry_run:
        table.add_row("Download errors", f"[red]{failed}[/red]")
    console.print(table)

    if log_path:
        with open(log_path, "w", encoding="utf-8") as fh:
            json.dump(log_entries, fh, ensure_ascii=False, indent=2)
        console.print(f"[dim]Log written to {log_path}[/dim]\n")

    return {"total": total, "ok": ok, "skipped": skipped, "failed": failed}
