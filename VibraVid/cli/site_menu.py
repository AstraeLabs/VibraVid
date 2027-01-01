# 30.10.26

from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from VibraVid.utils.system.keyboard import get_key

GLOBAL_KEY = "global"
GLOBAL_LABEL = "Global (global)"
DEFAULT_KEY = "0"
COLUMNS = 4
CELL_GAP = 3
LEFT_PAD = " "
BACKSPACE_KEYS = ("\x08", "\x7f")
CANCEL_KEYS = ("ESC", "\x03")


class SiteMenu:
    def __init__(self, choice_labels: dict[str, tuple[str, str]], category_colors: dict[str, str], console: Console, category_labels: dict[str, str] | None = None):
        self.category_labels = category_labels or {}
        self.choice_labels = choice_labels
        self.category_colors = category_colors
        self.console = console
        self.name_width = max([len(name) for name, _ in choice_labels.values()] + [len(GLOBAL_LABEL)])

    def run(self) -> str:
        typed = ""
        cursor: int | None = None
        with Live(self._render(typed, cursor=cursor), console=self.console, auto_refresh=False, vertical_overflow="visible") as live:
            while True:
                key = get_key()
                if key == "ENTER":
                    selection = self._selection(typed, cursor)
                    if selection is not None:
                        live.update(self._render(typed, active=False, cursor=cursor), refresh=True)
                        return selection
                elif key in CANCEL_KEYS:
                    live.update(self._render(typed, active=False, cursor=cursor), refresh=True)
                    raise KeyboardInterrupt
                elif key in ("LEFT", "RIGHT", "UP", "DOWN"):
                    cursor = self._move_cursor(typed, cursor, key)
                elif key in BACKSPACE_KEYS:
                    typed = typed[:-1]
                    cursor = None
                elif key == "SPACE":
                    typed += " "
                    cursor = None
                elif isinstance(key, str) and len(key) == 1 and key.isprintable():
                    typed += key
                    cursor = None
                live.update(self._render(typed, cursor=cursor), refresh=True)

    def _move_cursor(self, typed: str, cursor: int | None, direction: str) -> int | None:
        keys = self._matches(typed)
        if not keys:
            return None
        base = 0 if cursor is None else max(0, min(cursor, len(keys) - 1))
        if direction == "RIGHT":
            return (base + 1) % len(keys)
        if direction == "LEFT":
            return (base - 1) % len(keys)
        cols = self._columns()
        if direction == "DOWN":
            return base + cols if base + cols < len(keys) else base
        if direction == "UP":
            return base - cols if base - cols >= 0 else base
        return base

    def _selection(self, typed: str, cursor: int | None = None) -> str | None:
        """The site Enter picks for ``typed``: the cursor item when navigated with arrows, the default for an empty line, the exact index, else the first match; None if nothing matches."""
        keys = self._matches(typed)
        if cursor is not None and 0 <= cursor < len(keys):
            return keys[cursor]

        text = typed.strip().lower()
        if not text:
            return DEFAULT_KEY

        if text in keys:
            return text
        return keys[0] if keys else None

    def _matches(self, needle: str) -> list[str]:
        needle = needle.strip().lower()
        keys = [
            key
            for key, (name, cat) in self.choice_labels.items()
            if not needle or needle == key or needle in name.lower() or cat.startswith(needle) or needle in self.category_labels.get(cat, "").lower()
        ]
        if GLOBAL_KEY.startswith(needle):
            keys.append(GLOBAL_KEY)
        return keys

    def _cell_width(self) -> int:
        # "▎" + " " + " 0" (2) + " " + name_width
        return 5 + self.name_width

    def _columns(self) -> int:
        cell_width = self._cell_width()
        usable = max(cell_width, self.console.width - len(LEFT_PAD))
        return max(1, min(COLUMNS, (usable + CELL_GAP) // (cell_width + CELL_GAP)))

    def _divider(self) -> Text:
        cols = self._columns()
        width = min(self.console.width - len(LEFT_PAD), cols * self._cell_width() + (cols - 1) * CELL_GAP)
        return Text(LEFT_PAD + "─" * max(1, width), style="dim")

    def _legend(self) -> Text:
        counts: dict[str, int] = {}
        for _, cat in self.choice_labels.values():
            counts[cat] = counts.get(cat, 0) + 1

        legend = Text(LEFT_PAD)
        for index, (cat, color) in enumerate(self.category_colors.items()):
            if index:
                legend.append("   ")
            legend.append("● ", style=color)
            legend.append(self.category_labels.get(cat, cat.capitalize()), style=f"bold {color}")
            legend.append(f" ({counts.get(cat, 0)})", style="dim")
        return legend

    def _grid(self, typed: str, cursor: int | None = None) -> Text:
        keys = self._matches(typed)
        if not keys:
            return Text(f"{LEFT_PAD}no match", style="dim")

        if cursor is not None and 0 <= cursor < len(keys):
            selected_key = keys[cursor]
        else:
            selected_key = keys[0] if typed.strip() else None

        cells: list[Text] = []
        for key in keys:
            if key == GLOBAL_KEY:
                color = "magenta"
                idx_text = Text(" ✦", style="bold bright_magenta")
                name = Text.assemble(("Global", "bold bright_magenta"), (" (global)", "dim magenta"))
                if len(name) < self.name_width:
                    name.append(" " * (self.name_width - len(name)))
            else:
                name_value, cat = self.choice_labels[key]
                color = self.category_colors.get(cat, "white")
                idx_text = Text(f"{key:>2}", style=f"bold {color}")
                name = Text(name_value.ljust(self.name_width), style="bright_white")

            if key == selected_key:
                name.stylize("on #30343b")

            cell = Text("▎ ", style=color)
            cell.append_text(idx_text)
            cell.append(" ")
            cell.append_text(name)
            cells.append(cell)

        columns = self._columns()
        rows = [
            Text(LEFT_PAD) + Text(" " * CELL_GAP).join(cells[start : start + columns])
            for start in range(0, len(cells), columns)
        ]
        return Text("\n").join(rows)

    def _render(self, typed: str, active: bool = True, cursor: int | None = None) -> Group:
        default_category = self.choice_labels.get(DEFAULT_KEY, ("", ""))[1]
        default_color = self.category_colors.get(default_category, "bright_white")
        prompt = Text.assemble(
            (LEFT_PAD, ""),
            ("Select site", "bold bright_white"),
            (" (number or name) ", "dim"),
            (f"[{DEFAULT_KEY}]", f"bold {default_color}"),
            (": ", "dim"),
            (typed, "bold bright_white"),
        )
        if active:
            prompt.append(" ", style="reverse")
        return Group(self._legend(), self._divider(), self._grid(typed, cursor=cursor), Text(), prompt)
