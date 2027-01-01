# 28.10.26

"""The Fastfetch-styled status block (header + Host/Python/Mode/Vault rows) sits to the right of the gradient V banner and is read once."""

import io
import platform

import pytest
from rich.console import Console
from rich.text import Text

from VibraVid.utils.console import message
from VibraVid.utils.upload import update as updater

STATUS = (
    ("VibraVid", "[bold #7C3AED]1.5.0"),
    ("Host", "[cyan]windows x64[/] [dim]·[/] [purple]IT"),
    ("Python", "[yellow]3.13.0"),
    ("Mode", "[green]Source code"),
    ("Vault", "[yellow]1[/] [dim](claudio)"),
)
COLUMN_ROWS = (
    "VibraVid@1.5.0",
    "Host:   windows x64 · IT",
    "Python: 3.13.0",
    "Mode:   Source code",
    "Vault:  1 (claudio)",
)
ONE_LINE = "VibraVid: 1.5.0 · Host: windows x64 · IT · Python: 3.13.0 · Mode: Source code · Vault: 1 (claudio)"


def _rendered(status, width: int) -> list[str]:
    buf = io.StringIO()
    Console(file=buf, width=width, color_system=None).print(f"[#7C3AED]{message.banner_with_status(status, width)}")
    return [row for row in buf.getvalue().splitlines() if row.strip()]


@pytest.fixture(autouse=True)
def _fresh_status():
    updater.status_info.cache_clear()
    yield
    updater.status_info.cache_clear()


@pytest.mark.parametrize("width", [120, 80])
def test_each_item_has_its_own_row_in_one_column_right_of_the_art(width):
    art = _rendered(STATUS, width)

    assert len(art) == len(COLUMN_ROWS)
    rows = dict(zip(COLUMN_ROWS, art, strict=True))
    assert all(row.rstrip().endswith(item) for item, row in rows.items())
    assert len({row.index(item) for item, row in rows.items()}) == 1  # one below the other
    # Values on the key:value rows (Host, Python, Mode, Vault) are vertically aligned
    kv_value_cols = {
        row.index(item.split(None, 1)[1])
        for item, row in list(rows.items())[1:]
    }
    assert len(kv_value_cols) == 1


def test_the_column_clears_the_widest_row_of_the_art():
    art = _rendered((), 120)
    with_status = _rendered(STATUS, 120)

    widest = max(len(row.rstrip()) for row in art)
    assert with_status[0].index("VibraVid@") >= widest + message.STATUS_GAP


def test_a_narrow_terminal_keeps_the_banner_whole_and_puts_the_column_under_it():
    art = _rendered(STATUS, 34)

    assert len(art) == 5 + len(COLUMN_ROWS)
    assert all(label not in " ".join(art[:5]) for label in ("Host", "Python", "Mode", "Vault"))
    assert tuple(row.strip() for row in art[5:]) == COLUMN_ROWS
    assert len({row.index(row.strip()) for row in art[5:]}) == 1


def test_without_a_status_the_banner_is_as_it_was():
    assert message.banner_with_status((), 120) == message.BANNER


def test_the_status_is_read_once_however_many_pages_redraw_the_banner(monkeypatch):
    calls = []
    monkeypatch.setattr(updater, "get_execution_mode", lambda: calls.append(1) or "source_code")
    monkeypatch.setattr(updater, "_configured_vault_names", lambda: ["claudio", "unshackle"])

    first = updater.status_info()
    for _ in range(5):
        assert updater.status_info() is first

    assert len(calls) == 1
    assert [label for label, _ in first] == ["VibraVid", "Host", "Python", "Mode", "Vault"]
    assert Text.from_markup(dict(first)["Vault"]).plain == "2 (claudio, unshackle)"


def test_vault_status_truncates_after_two_names(monkeypatch):
    monkeypatch.setattr(updater, "get_execution_mode", lambda: "source_code")
    monkeypatch.setattr(updater, "_configured_vault_names", lambda: ["claudio", "unshackle", "blank_space", "drmhub"])

    assert Text.from_markup(dict(updater.status_info())["Vault"]).plain == "4 (claudio, unshackle, ...)"


def test_the_status_reports_python_version_and_fits_on_80_cols(monkeypatch):
    monkeypatch.setattr(updater, "get_execution_mode", lambda: "source_code")
    monkeypatch.setattr(updater, "_configured_vault_names", lambda: ["claudio"])
    monkeypatch.setattr(updater, "_cached_newer_version", lambda _cur: None)
    info = updater.status_info()

    assert Text.from_markup(dict(info)["Python"]).plain == platform.python_version()
    assert message.status_column(info, 80) != message.UNDER_BANNER_INDENT


def test_cached_newer_version_adds_inline_update_tag(monkeypatch):
    monkeypatch.setattr(updater, "get_execution_mode", lambda: "source_code")
    monkeypatch.setattr(updater, "_configured_vault_names", lambda: ["claudio"])
    monkeypatch.setattr(updater, "_cached_newer_version", lambda _cur: "9.9.9")

    version = Text.from_markup(dict(updater.status_info())["VibraVid"]).plain
    assert "(new: 9.9.9)" in version


def test_with_the_banner_shown_update_does_not_duplicate_links(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(updater, "console", Console(file=buf, width=120, color_system=None))
    monkeypatch.setattr(updater, "SHOW", True)
    monkeypatch.setattr(updater, "status_info", lambda: STATUS)

    updater.update()

    assert buf.getvalue() == "\n"


def test_with_the_banner_switched_off_the_items_print_on_one_line(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(updater, "console", Console(file=buf, width=200, color_system=None))
    monkeypatch.setattr(updater, "SHOW", False)
    monkeypatch.setattr(updater, "status_info", lambda: STATUS)

    updater.update()

    assert buf.getvalue().strip() == ONE_LINE
