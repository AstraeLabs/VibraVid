"""Log messages are written as f-strings: no `logger.info("... %s", value)` anywhere in the program."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = ("VibraVid", "GUI", "docker")
METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}


def _percent_logs(source: bytes) -> list[int]:
    """Line of every log call that passes values next to its message instead of inside it."""
    found = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or call.func.attr not in METHODS:
            continue
        if "log" not in ast.unparse(call.func.value).lower():
            continue
        values = call.args[1:] if call.func.attr == "log" else call.args  # `log(level, message)`
        if len(values) > 1:
            found.append(call.lineno)
    return found


@pytest.mark.parametrize(
    "line, expected",
    [
        ('logger.warning("failed: %s", exc)', [1]),
        ('state.log.info("%d items", 3)', [1]),
        ('logger.log(10, "%s", line)', [1]),
        ('logger.warning(f"failed: {exc}", exc_info=True)', []),
        ('logger.log(10, f"{line}")', []),
        ('console.print("a", "b")', []),
    ],
)
def test_the_check_itself(line, expected):
    assert _percent_logs(line.encode()) == expected


@pytest.mark.parametrize("folder", FOLDERS)
def test_no_percent_logs(folder):
    files = sorted((ROOT / folder).rglob("*.py"))
    found = [f"{path.relative_to(ROOT)}:{line}" for path in files for line in _percent_logs(path.read_bytes())]

    assert files
    assert not found, "use an f-string in these log calls:\n" + "\n".join(found)
