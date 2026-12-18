# 17.12.26

from __future__ import annotations

import json
from pathlib import Path

from VibraVid.core.music_import import (
    ImportedTrack,
    find_best_match,
    load_tracks,
    run_csv_import,
    score_candidate,
)


def test_load_tracks_exportify_csv_and_generic_csv(tmp_path: Path):
    exportify = tmp_path / "spotify.csv"
    exportify.write_text(
        "Track URI,Track Name,Artist Name(s),Album Name,Album Release Date,Duration (ms),ISRC\n"
        "spotify:track:1,Instant Crush (feat. Julian Casablancas),Daft Punk; Julian Casablancas,Random Access Memories,2013-05-17,337560,USQX91300108\n"
        "spotify:track:2,Vele Nere,Silent Bob,Vele Nere,2022-07-01,185000,IT1234567890\n",
        encoding="utf-8-sig",
    )
    tracks = load_tracks(exportify)
    assert len(tracks) == 2
    assert tracks[0].title == "Instant Crush (feat. Julian Casablancas)"
    assert tracks[0].artists == "Daft Punk; Julian Casablancas"
    assert tracks[0].duration_ms == 337560
    assert tracks[0].isrc == "USQX91300108"

    generic = tmp_path / "simple.csv"
    generic.write_text("Title,Artist,Duration\nOne More Time,Daft Punk,5:20\n", encoding="utf-8")
    g_tracks = load_tracks(generic)
    assert len(g_tracks) == 1
    assert g_tracks[0].title == "One More Time"
    assert g_tracks[0].duration_ms == 320_000


def test_load_tracks_spotify_gdpr_json_and_txt(tmp_path: Path):
    pl_json = tmp_path / "Playlist1.json"
    pl_json.write_text(
        json.dumps(
            {
                "playlists": [
                    {
                        "name": "Roadtrip",
                        "items": [
                            {"track": {"trackName": "Aerodynamic", "artistName": "Daft Punk", "albumName": "Discovery"}}
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    pl_tracks = load_tracks(pl_json)
    assert len(pl_tracks) == 1
    assert pl_tracks[0].title == "Aerodynamic"
    assert pl_tracks[0].source_playlist == "Roadtrip"

    lib_json = tmp_path / "YourLibrary.json"
    lib_json.write_text(
        json.dumps({"tracks": [{"artist": "Justice", "album": "Cross", "track": "D.A.N.C.E."}]}),
        encoding="utf-8",
    )
    lib_tracks = load_tracks(lib_json)
    assert len(lib_tracks) == 1
    assert lib_tracks[0].title == "D.A.N.C.E." and lib_tracks[0].artists == "Justice"

    txt = tmp_path / "list.txt"
    txt.write_text("# comment\nDaft Punk - Harder Better Faster Stronger\n\nSolo Title\n", encoding="utf-8")
    txt_tracks = load_tracks(txt)
    assert len(txt_tracks) == 2
    assert txt_tracks[0].artists == "Daft Punk" and txt_tracks[0].title == "Harder Better Faster Stronger"
    assert txt_tracks[1].artists == "" and txt_tracks[1].title == "Solo Title"


def test_matcher_prefers_exact_isrc_and_normalizes_feat():
    track = ImportedTrack(
        title="Instant Crush (feat. Julian Casablancas)",
        artists="Daft Punk; Julian Casablancas",
        duration_ms=337_000,
        isrc="USQX91300108",
    )
    exact_hit = {"id": "67238732", "title": "Instant Crush", "artist": "Daft Punk", "duration": 337, "isrc": "USQX91300108"}
    searched = []

    match, score = find_best_match(
        track,
        search_fn=lambda q: searched.append(q) or [],
        lookup_isrc=lambda code: exact_hit if code == "USQX91300108" else None,
    )
    assert match == exact_hit and score == 1.0
    assert searched == []  # skipped search on exact ISRC hit

    # Without ISRC, fuzzy scoring matches and rejects wrong artist
    track_no_isrc = ImportedTrack(title="Instant Crush (feat. Julian Casablancas)", artists="Daft Punk", duration_ms=337_000)
    candidates = [
        {"id": "1", "title": "Instant Crush", "artist": "Cover Band", "duration": 337},
        {"id": "2", "title": "Instant Crush", "artist": "Daft Punk", "duration": 338},
    ]
    best, fuzzy_score = find_best_match(track_no_isrc, search_fn=lambda q: candidates)
    assert best is not None and best["id"] == "2"
    assert fuzzy_score > 0.95
    assert score_candidate(track_no_isrc, candidates[1]) == fuzzy_score


def test_run_csv_import_dry_run_limit_and_log(tmp_path: Path):
    csv_file = tmp_path / "export.csv"
    csv_file.write_text(
        "Track Name,Artist Name(s),Duration (ms)\n"
        "One More Time,Daft Punk,320000\n"
        "Unknown Song XYZ,Nobody,100000\n"
        "Third Track,Daft Punk,200000\n",
        encoding="utf-8",
    )
    log_file = tmp_path / "report.json"
    downloaded = []

    def _search(q: str):
        if "one more time" in q.lower():
            return [{"id": "dz-1", "title": "One More Time", "artist": "Daft Punk", "album": "Discovery", "duration": 320}]
        return []

    summary = run_csv_import(
        str(csv_file),
        service_name="deezer",
        search_fn=_search,
        download_fn=lambda m: downloaded.append(m["id"]) or "/tmp/out.flac",
        dry_run=True,
        limit=2,
        log_path=str(log_file),
    )
    assert summary == {"total": 2, "ok": 1, "skipped": 1, "failed": 0}
    assert downloaded == []
    report = json.loads(log_file.read_text(encoding="utf-8"))
    assert len(report) == 2 and report[0]["matched"] is True and report[1]["matched"] is False
