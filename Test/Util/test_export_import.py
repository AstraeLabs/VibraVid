# 19.10.26

"""``--export`` writes the resolved media of any protocol to JSON, ``--import`` downloads it back."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from VibraVid.cli.command import download as download_cmd
from VibraVid.cli.run import setup_argument_parser
from VibraVid.core.downloader.util import _export
from VibraVid.core.downloader.util._export import export_media, read_export, write_export, write_keys
from VibraVid.core.ui.tracker import context_tracker
from VibraVid.remote.capture import _wire_enc_override
from VibraVid.remote.factory import _enc_override
from VibraVid.remote.models import ResolvedMedia

KEY = "aa" * 16 + ":" + "bb" * 16


@pytest.fixture(autouse=True)
def _fresh_run(monkeypatch):
    """Each test is a new run: no file counts as already written."""
    monkeypatch.setattr(_export, "_written", [])
    yield
    context_tracker.export_file = None
    context_tracker.export_minimal = False
    context_tracker.export_keys = None


def _media(kind="dash", **kw):
    return ResolvedMedia(kind=kind, url=f"https://cdn.example/{kind}", title="Bunny", media_type="Film", site="appletv", **kw)


@pytest.mark.parametrize("kind", ["mp4", "hls", "dash", "ism"])
def test_every_protocol_round_trips_through_the_file(kind, tmp_path):
    media = _media(kind, key=[KEY], has_drm=True, post_process={"kind": "song"})
    file = tmp_path / "out.json"

    assert write_export(media, str(file)) == str(file)
    (back,) = read_export(str(file))

    assert (back.kind, back.url, back.title, back.site) == (kind, media.url, "Bunny", "appletv")
    assert back.key == [KEY]
    assert back.version == 1 and back.vibravid_version


def test_the_file_carries_the_import_command_and_only_what_a_download_needs(tmp_path):
    media = _media("dash", manifest_content="<MPD/>", key=[KEY], headers={"User-Agent": "x"}, cookies={"a": "b"},
                   license_url="https://lic", license_headers={"h": "v"}, license_data="d", license_certificate="c")
    file = tmp_path / "out.json"
    write_export(media, str(file))
    (entry,) = json.loads(file.read_text(encoding="utf-8"))

    assert entry["cmd"] == f"python manual.py --down '{media.url}' --key {KEY} -o 'Bunny'"
    assert list(entry)[0] == "cmd"
    for gone in ("manifest_content", "headers", "cookies", "license_url", "license_headers", "license_data", "license_certificate", "max_segments", "max_time",
                 "desc", "exported_at", "post_process", "hls_enc_override", "display_selected_only", "custom_filters", "manifest_refresh",
                 "license_proxy", "has_drm", "drm_preference"):
        assert gone not in entry
    assert entry["key"] == [KEY]


def test_entries_of_one_run_pile_up_but_a_new_run_starts_afresh(tmp_path, monkeypatch):
    file = str(tmp_path / "out.json")
    write_export(_media("hls"), file)
    write_export(_media("dash"), file)
    assert [m.kind for m in read_export(file)] == ["hls", "dash"]

    monkeypatch.setattr(_export, "_written", [])
    write_export(_media("ism"), file)
    assert [m.kind for m in read_export(file)] == ["ism"]


def test_the_default_file_collects_episodes_across_runs_and_replaces_a_repeated_one(tmp_path, monkeypatch):
    monkeypatch.setattr(_export.config_manager, "base_path", str(tmp_path), raising=False)

    def episode(n, kind):
        return ResolvedMedia(kind=kind, url=f"https://cdn.example/{n}", title="Show", media_type="Serie", site="netflix", season=1, episode=n)

    write_export(episode(1, "hls"), "")
    monkeypatch.setattr(_export, "_written", [])
    path = write_export(episode(2, "dash"), "")
    monkeypatch.setattr(_export, "_written", [])
    write_export(episode(1, "ism"), "")

    assert [(m.episode, m.kind) for m in read_export(path)] == [(2, "dash"), (1, "ism")]


def test_the_default_file_is_named_after_site_type_and_title(tmp_path, monkeypatch):
    monkeypatch.setattr(_export.config_manager, "base_path", str(tmp_path), raising=False)
    path = write_export(_media("hls"), "")
    assert path.endswith("appletv_Film_Bunny.json") and path.endswith(str(Path(".cache") / "export" / "appletv_Film_Bunny.json"))


def test_the_hls_aes_key_survives_the_json_as_hex():
    override = {"method": "AES-128", "key_bytes": bytes(range(16)), "iv": "00" * 16}
    wired = json.loads(json.dumps(_wire_enc_override(override)))
    assert wired["key_bytes"] == bytes(range(16)).hex()
    assert _enc_override(wired) == override


@pytest.mark.parametrize(
    "content, message",
    [("not json", "could not parse"), ('{"a": 1}', "no 'kind'/'url'"), ('"text"', "JSON array")],
)
def test_a_bad_file_is_refused_with_a_readable_message(tmp_path, content, message):
    file = tmp_path / "bad.json"
    file.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_export(str(file))


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(ValueError, match="file not found"):
        read_export(str(tmp_path / "nope.json"))


def _import(monkeypatch, tmp_path, entries, **args):
    file = tmp_path / "in.json"
    file.write_text(json.dumps([m.to_wire() for m in entries]), encoding="utf-8")
    seen = []

    def fake_download(media, path, **kw):
        seen.append((media.kind, path))
        ok = not media.url.endswith("/fail")
        return SimpleNamespace(ok=ok, error=None if ok else "boom")

    monkeypatch.setattr("VibraVid.remote.factory.download_media", fake_download)
    result = download_cmd.handle_import(SimpleNamespace(import_file=str(file), **args))
    return result, seen


def test_import_downloads_each_entry_with_the_matching_kind(monkeypatch, tmp_path):
    entries = [_media(kind) for kind in ("mp4", "hls", "dash", "ism")]
    result, seen = _import(monkeypatch, tmp_path, entries)
    assert result == (True, True)
    assert [kind for kind, _ in seen] == ["mp4", "hls", "dash", "ism"]


def test_import_reports_failure_but_keeps_going(monkeypatch, tmp_path):
    entries = [_media("hls"), ResolvedMedia(kind="dash", url="https://cdn.example/fail"), _media("ism")]
    result, seen = _import(monkeypatch, tmp_path, entries)
    assert result == (True, False)
    assert len(seen) == 3


def test_import_uses_dash_o_only_for_a_single_entry(monkeypatch, tmp_path):
    _, seen = _import(monkeypatch, tmp_path, [_media("hls")], output=str(tmp_path / "one.mkv"))
    assert seen[0][1].endswith("one.mkv")

    _, seen = _import(monkeypatch, tmp_path, [_media("hls"), _media("dash")], output=str(tmp_path / "one.mkv"))
    assert not any(path.endswith("one.mkv") for _, path in seen)


def test_import_without_the_flag_is_not_handled():
    assert download_cmd.handle_import(SimpleNamespace(import_file=None)) == (False, False)


def test_import_of_a_bad_file_fails_cleanly(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("nope", encoding="utf-8")
    assert download_cmd.handle_import(SimpleNamespace(import_file=str(bad))) == (True, False)


def test_the_flags_are_parsed_and_the_old_one_is_gone():
    parser, _ = setup_argument_parser({})
    assert parser.parse_args([]).export_file is None
    assert parser.parse_args(["--export"]).export_file == ""
    assert parser.parse_args(["--export", "a.json"]).export_file == "a.json"
    assert parser.parse_args(["--import", "a.json"]).import_file == "a.json"
    with pytest.raises(SystemExit):
        parser.parse_args(["--down-json", "a.json"])


def test_the_command_names_a_tv_episode_and_repeats_every_key():
    media = _media("hls", key=[KEY, "cc" * 16 + ":" + "dd" * 16], season=2, episode=5, episode_name="Pilot: Part\\1")
    assert _export._download_command(media) == (
        f"python manual.py --down '{media.url}' --key {KEY} --key {'cc' * 16}:{'dd' * 16} -o 'Bunny S2_E5 Pilot_ Part_1'"
    )


def test_minimal_export_leaves_out_every_link_and_the_tracks(tmp_path):
    media = _media("dash", manifest_content="<MPD/>", key=[KEY], tracks=[{"type": "video", "url": "https://cdn.example/v.mp4", "resolution": "1920x1080"}])
    media.url = "custom://svc/1"
    context_tracker.export_minimal = True
    file = tmp_path / "out.json"
    write_export(media, str(file))
    (entry,) = json.loads(file.read_text(encoding="utf-8"))

    for gone in ("url", "cmd", "tracks"):
        assert gone not in entry
    assert entry["key"] == [KEY] and entry["title"] == "Bunny" and entry["kind"] == "dash"


def test_minimal_export_also_hides_the_command_of_a_plain_manifest(tmp_path):
    context_tracker.export_minimal = True
    file = tmp_path / "out.json"
    write_export(_media("hls", key=[KEY]), str(file))
    (entry,) = json.loads(file.read_text(encoding="utf-8"))
    assert "cmd" not in entry and "url" not in entry


def test_a_normal_export_keeps_links_and_tracks(tmp_path):
    media = _media("dash", manifest_content="<MPD/>", tracks=[{"type": "video", "url": "https://cdn.example/v.mp4"}])
    media.url = "custom://svc/1"
    file = tmp_path / "out.json"
    write_export(media, str(file))
    (entry,) = json.loads(file.read_text(encoding="utf-8"))
    assert entry["url"] == "https://cdn.example/v.mp4" and entry["tracks"]


def test_export_minimal_flag_is_parsed():
    parser, _ = setup_argument_parser({})
    assert parser.parse_args([]).export_minimal is False
    assert parser.parse_args(["--export", "--export-minimal"]).export_minimal is True
    with pytest.raises(SystemExit):
        parser.parse_args(["--export-no-url"])


def _keys_of(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def test_the_keys_file_holds_only_kid_and_key(tmp_path):
    file = tmp_path / "keys.json"
    media = _media("dash", key=[KEY, "CC" * 16 + ":" + "DD" * 16])

    assert write_keys(media, str(file)) == str(file)
    assert _keys_of(file) == {"aa" * 16: "bb" * 16, "cc" * 16: "dd" * 16}
    assert _export.get_written_exports() == [str(file)]


def test_a_single_key_given_as_text_is_exported_too(tmp_path):
    file = tmp_path / "keys.json"
    write_keys(_media("mp4", key=KEY), str(file))
    assert _keys_of(file) == {"aa" * 16: "bb" * 16}


@pytest.mark.parametrize("key", [None, [], "", ["bb" * 16]])
def test_a_title_without_keys_writes_no_file(tmp_path, capsys, key):
    file = tmp_path / "keys.json"
    assert write_keys(_media("hls", key=key), str(file)) is None
    assert not file.exists()
    assert "No keys to export for Bunny" in capsys.readouterr().out


def test_the_default_keys_file_collects_the_episodes_and_stands_next_to_the_export(tmp_path, monkeypatch):
    monkeypatch.setattr(_export.config_manager, "base_path", str(tmp_path), raising=False)
    first = write_keys(_media("dash", key=[KEY]), "")
    monkeypatch.setattr(_export, "_written", [])
    second = write_keys(_media("dash", key=["cc" * 16 + ":" + "dd" * 16]), "")

    assert first == second == str(tmp_path / ".cache" / "export" / "appletv_Film_Bunny_keys.json")
    assert _keys_of(first) == {"aa" * 16: "bb" * 16, "cc" * 16: "dd" * 16}


def test_a_chosen_keys_file_starts_afresh_at_each_run(tmp_path, monkeypatch):
    file = str(tmp_path / "keys.json")
    write_keys(_media("dash", key=[KEY]), file)
    monkeypatch.setattr(_export, "_written", [])
    write_keys(_media("dash", key=["cc" * 16 + ":" + "dd" * 16]), file)
    assert _keys_of(file) == {"cc" * 16: "dd" * 16}


@pytest.mark.parametrize("export, keys", [(True, False), (False, True), (True, True), (False, False)])
def test_each_flag_writes_its_own_file(tmp_path, export, keys):
    export_file, keys_file = tmp_path / "out.json", tmp_path / "keys.json"
    context_tracker.export_file = str(export_file) if export else None
    context_tracker.export_keys = str(keys_file) if keys else None

    assert context_tracker.exporting is (export or keys)
    export_media(_media("hls", key=[KEY]))
    assert (export_file.exists(), keys_file.exists()) == (export, keys)


def test_export_keys_alone_stops_a_direct_mp4_before_the_download(tmp_path, monkeypatch):
    from VibraVid.core.downloader import mp4

    file = tmp_path / "keys.json"
    monkeypatch.setattr(mp4, "download_delay", lambda: 0)
    monkeypatch.setattr(mp4, "MP4FileDownloader", lambda *a, **k: pytest.fail("it must not download"))
    monkeypatch.setattr(context_tracker, "capture", None)
    context_tracker.export_keys = str(file)

    assert mp4.MP4_Downloader("https://cdn.example/a.mp4", str(tmp_path / "a.mp4"), key=KEY)[1] is False
    assert _keys_of(file) == {"aa" * 16: "bb" * 16}


def test_export_keys_flag_is_parsed():
    parser, _ = setup_argument_parser({})
    assert parser.parse_args([]).export_keys is None
    assert parser.parse_args(["--export-keys"]).export_keys == ""
    args = parser.parse_args(["--export-keys", "k.json"])
    assert (args.export_keys, args.export_file) == ("k.json", None)
