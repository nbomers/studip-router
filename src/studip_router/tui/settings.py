"""Settings screen: one row per setting, options side by side (Monkeytype style).

h/l or ←/→ change the focused row, j/k move between rows. Every change is
validated and written to the config file immediately, keeping its comments.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from rich.cells import cell_len
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Button, Footer, Static

from .. import auth, paths, schedule
from ..api import normalize_base_url
from ..config import Config, ConfigError
from ..config_edit import get_value, open_in_editor, set_value
from ..report import esc
from .widgets import ActionBar, ConfirmScreen, TextScreen

THEMES = [
    "tokyo-night",
    "catppuccin-mocha",
    "nord",
    "gruvbox",
    "dracula",
    "rose-pine",
    "textual-dark",
    "textual-light",
]
AUTO_SYNC = [
    (0, "off"),
    (30, "30 min"),
    (60, "1 h"),
    (120, "2 h"),
    (360, "6 h"),
    (720, "12 h"),
    (1440, "daily"),
]


# Settings that can cost files or create many folders: switching them on asks first.
RISKY: dict[tuple[tuple[str, ...], Any], tuple[str, str]] = {
    (("sync", "on_update"), "overwrite"): (
        "Replace changed files instead of keeping both?",
        "When a lecturer updates a file, your copy is replaced and the old version is "
        "gone. Copies you edited are still kept (the update goes next to them as _v2). "
        "If you write notes into PDFs, keep 'keep both'.",
    ),
    (("sync", "create_missing_dirs"), True): (
        "Create missing rule target folders?",
        "A typo in a rule's target then creates a new folder instead of being reported.",
    ),
}


@dataclass
class Setting:
    label: str
    help: str
    options: list[tuple[Any, str]]
    current: Callable[[Config], Any]
    keys: tuple[str, ...] = ()
    to_config: Callable[[Config, Any], Any] = field(default=lambda _cfg, v: v)
    special: str = ""  # handled by the screen instead of a plain config write
    edit_parse: Callable[[str], Any] | None = None
    parse: Callable[[str], Any] | None = None  # free text (Enter edits) instead of options


def _home(path: Any) -> str:
    p = Path(path)
    home = Path.home()
    if p == home:
        return "~"
    if p.is_relative_to(home):
        return "~/" + p.relative_to(home).as_posix()
    return str(p)


def _list(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


def _float_mb(text: str) -> float:
    return float(text.strip().replace(",", "."))


ON_OFF = [(True, "on"), (False, "off")]


def _videos(cfg: Config, on: bool) -> list[str]:
    others = [m for m in cfg.exclude.mime if m != "video/*"]
    return ([*others, "video/*"]) if on else others


SECTIONS: list[tuple[str, list[Setting]]] = [
    (
        "folders",
        [
            Setting(
                "course folders in",
                "the folder that holds one folder per course · Enter to change",
                [],
                lambda c: _home(c.root),
                ("sync", "root"),
                parse=str,
            ),
            Setting(
                "new course gets",
                "subfolders of every new course folder · Enter to change",
                [],
                lambda c: ", ".join(c.course_folders),
                ("sync", "course_folders"),
                parse=_list,
            ),
            Setting(
                "default folder",
                "for files nothing else places · Enter to change",
                [],
                lambda c: c.default_target,
                ("sync", "default_target"),
                parse=str,
            ),
        ],
    ),
    (
        "sync",
        [
            Setting(
                "semester",
                "which courses sync looks at",
                [("current", "current"), ("all", "all")],
                lambda c: c.semester,
                ("sync", "semester"),
            ),
            Setting(
                "changed files",
                "a file was updated on Stud.IP",
                [("version", "keep both (_v2)"), ("overwrite", "replace"), ("skip", "skip")],
                lambda c: c.on_update,
                ("sync", "on_update"),
            ),
            Setting(
                "name conflicts",
                "two files want the same name",
                [("suffix", "add _2"), ("skip", "skip"), ("error", "report")],
                lambda c: c.on_conflict,
                ("sync", "on_conflict"),
            ),
            Setting(
                "follow renames",
                "rename the local copy when a file is renamed on Stud.IP",
                ON_OFF,
                lambda c: c.follow_renames,
                ("sync", "follow_renames"),
            ),
            Setting(
                "auto-route",
                "no rule matches: use the Stud.IP folder name (Übung, Folien, ...)",
                ON_OFF,
                lambda c: c.auto_route,
                ("sync", "auto_route"),
            ),
            Setting(
                "watch dates",
                "report cancelled, moved and re-roomed course dates after a sync",
                ON_OFF,
                lambda c: c.watch_dates,
                ("sync", "watch_dates"),
            ),
            Setting(
                "create folders",
                "create missing target folders of rules",
                ON_OFF,
                lambda c: c.create_missing_dirs,
                ("sync", "create_missing_dirs"),
            ),
            Setting(
                "auto-sync",
                "run sync automatically in the background with desktop notifications",
                AUTO_SYNC,
                lambda c: _auto_sync_minutes(),
                special="schedule",
            ),
            Setting(
                "notifications",
                "desktop notification after background syncs",
                ON_OFF,
                lambda c: c.notify,
                ("sync", "notify"),
            ),
        ],
    ),
    (
        "files",
        [
            Setting(
                "skip videos",
                "never download video files",
                ON_OFF,
                lambda c: "video/*" in c.exclude.mime,
                ("sync", "exclude", "mime"),
                to_config=_videos,
            ),
            Setting(
                "size limit",
                "skip larger files · Enter to type any MB value (0 = no limit)",
                [
                    (0, "none"),
                    (50, "50 MB"),
                    (100, "100 MB"),
                    (200, "200 MB"),
                    (500, "500 MB"),
                    (1000, "1 GB"),
                ],
                lambda c: c.exclude.max_size_mb or 0,
                ("sync", "exclude", "max_size_mb"),
                edit_parse=_float_mb,
            ),
            Setting(
                "courseware",
                "also sync files from Courseware pages (needs more requests)",
                ON_OFF,
                lambda c: c.courseware,
                ("sync", "courseware"),
            ),
            Setting(
                "unzip archives",
                "extract .zip files into a folder, remove the archive",
                ON_OFF,
                lambda c: c.unzip,
                ("sync", "unzip"),
            ),
        ],
    ),
    (
        "names",
        [
            Setting(
                "number padding",
                "lecture-1.pdf → lecture-01.pdf",
                [(0, "off"), (2, "01"), (3, "001")],
                lambda c: c.rename.pad_numbers,
                ("rename", "pad_numbers"),
            ),
            Setting(
                "spaces",
                "how spaces in file names are written",
                [("keep", "keep"), ("_", "under_score"), ("-", "dash-ed")],
                lambda c: c.rename.spaces,
                ("rename", "spaces"),
            ),
            Setting(
                "umlauts",
                "ä ö ü ß",
                [("keep", "keep"), ("transliterate", "ae oe ue ss")],
                lambda c: c.rename.umlauts,
                ("rename", "umlauts"),
            ),
            Setting(
                "lower case",
                "write all names in lower case",
                ON_OFF,
                lambda c: c.rename.lowercase,
                ("rename", "lowercase"),
            ),
            Setting(
                "portable names",
                'replace : * ? " < > | (Windows, OneDrive, iCloud)',
                ON_OFF,
                lambda c: c.rename.portable,
                ("rename", "portable"),
            ),
        ],
    ),
    (
        "app",
        [
            Setting(
                "theme",
                "colours of this interface",
                [(t, t) for t in THEMES],
                lambda c: c.ui_theme,
                ("ui", "theme"),
                special="theme",
            ),
            Setting(
                "update check",
                "once a week check online for a newer version of studip-router",
                ON_OFF,
                lambda c: c.update_check,
                ("ui", "update_check"),
            ),
        ],
    ),
    (
        "account",
        [
            Setting(
                "Stud.IP address",
                "web address of your university's Stud.IP · Enter to change",
                [],
                lambda c: c.base_url,
                ("server", "base_url"),
                parse=normalize_base_url,
            ),
            Setting(
                "username",
                "your Stud.IP login name · Enter to change",
                [],
                lambda c: c.username,
                ("server", "username"),
                parse=lambda s: s.strip(),
            ),
        ],
    ),
]


def _auto_sync_minutes() -> int:
    try:
        st = schedule.status(paths.profile())
    except OSError:
        return 0
    return (st.interval_minutes or 120) if st.installed else 0


class SettingRow(Widget, can_focus=True):
    """label · help on the left, options side by side on the right."""

    DEFAULT_CSS = """
    SettingRow { height: 1; padding: 0 2; }
    SettingRow:focus { height: auto; min-height: 2; background: $accent 25%; }
    """
    BINDINGS: ClassVar = [
        Binding("left,h", "move(-1)", "←", show=False),
        Binding("right,l", "move(1)", "→", show=False),
        Binding("enter,space", "edit_or_move", "Change", show=False),
    ]

    class Changed(Message):
        def __init__(self, row: SettingRow, value: Any) -> None:
            super().__init__()
            self.row = row
            self.value = value

    def __init__(self, setting: Setting, value: Any) -> None:
        super().__init__()
        self.inactive = ""  # why the value has no effect right now ("" = it has)
        self.setting = setting
        self.value = value
        self._spans: list[tuple[int, int, Any]] = []

    def set_value(self, value: Any) -> None:
        self.value = value
        self.refresh()

    def _index(self) -> int:
        values = [v for v, _ in self.setting.options]
        return values.index(self.value) if self.value in values else -1

    def render(self) -> Text:
        focused = self.has_focus
        accent = getattr(self.app.current_theme, "accent", None) or "magenta"
        text = Text()
        text.append("▸ " if focused else "  ", style=f"bold {accent}" if focused else "")
        text.append(f"{self.setting.label:<18}", style="bold" if focused else "")
        self._spans = []
        if self.setting.parse is not None:  # free text
            start = cell_len(text.plain)
            text.append(f" {self.value} ", style=f"bold black on {accent}" if focused else "bold")
            self._spans = [(start, cell_len(text.plain), "<edit>")]
            self._help(text, focused)
            return text
        full = sum(cell_len(label) + 3 for _, label in self.setting.options)
        if full > max(self.size.width - 24, 20):  # too wide: show "◂ value ▸" instead
            index = self._index()
            label = self.setting.options[index][1] if index >= 0 else str(self.value)
            prev_start = cell_len(text.plain)
            text.append(" ◂ ", style="bold" if focused else "dim")
            prev_end = cell_len(text.plain)
            val_style = "bold dim reverse" if self.inactive else f"bold black on {accent}"
            text.append(f" {label} ", style=val_style)
            next_start = cell_len(text.plain)
            text.append(" ▸ ", style="bold" if focused else "dim")
            next_end = cell_len(text.plain)
            if index >= 0:
                text.append(f" {index + 1}/{len(self.setting.options)}", style="dim")
            else:
                text.append(" (custom)", style="italic dim")
            if self.inactive:
                text.append(f" {self.inactive}", style="italic dim")
            self._spans = [
                (prev_start, prev_end, "<prev>"),
                (next_start, next_end, "<next>"),
            ]
            self._help(text, focused)
            return text
        for value, label in self.setting.options:
            start = cell_len(text.plain)
            selected = value == self.value
            if selected and self.inactive:  # kept, but greyed: it does nothing now
                text.append(f" {label} ", style="bold dim reverse")
            elif selected:
                text.append(f" {label} ", style=f"bold black on {accent}")
            else:
                text.append(f" {label} ", style="dim" if not focused else "")
            self._spans.append((start, cell_len(text.plain), value))
            text.append(" ")
        if self._index() == -1:
            text.append(f" (custom: {self.value})", style="italic dim")
        if self.inactive:
            text.append(f" {self.inactive}", style="italic dim")
        self._help(text, focused)
        return text

    def _help(self, text: Text, focused: bool) -> None:
        """The explanation only under the focused row: the list stays short."""
        if focused:
            text.append(f"\n    {self.setting.help}", style="dim italic")

    def action_edit_or_move(self) -> None:
        if self.setting.parse is not None:
            self.post_message(self.Changed(self, "<edit>"))
        elif self.setting.edit_parse is not None:
            self.post_message(self.Changed(self, "<custom>"))
        else:
            self.action_move(1)

    def action_move(self, step: int) -> None:
        if self.setting.parse is not None:
            return  # free-text rows open only on Enter, Space, or click
        options = self.setting.options
        index = self._index()
        new = options[(index + step) % len(options)][0] if index >= 0 else options[0][0]
        self.post_message(self.Changed(self, new))

    def on_click(self, event: events.Click) -> None:
        if event.y != 0:
            return
        x = event.x - self.content_offset.x
        for start, end, value in self._spans:
            if not start <= x < end:
                continue
            if value == "<edit>":
                self.post_message(self.Changed(self, "<edit>"))
            elif value == "<prev>":
                self.action_move(-1)
            elif value == "<next>":
                self.action_move(1)
            elif value != self.value:
                self.post_message(self.Changed(self, value))

    def on_focus(self) -> None:
        self.scroll_visible(animate=False)
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()


# What most people change; everything else sits under "advanced".
ESSENTIALS = (
    "course folders in",
    "default folder",
    "auto-sync",
    "notifications",
    "skip videos",
    "size limit",
    "unzip archives",
    "theme",
)


class AdvancedToggle(Widget, can_focus=True):
    """A row that opens and closes the advanced settings (Enter, Space, ←/→)."""

    DEFAULT_CSS = """
    AdvancedToggle { height: 1; padding: 0 2; margin-top: 1; }
    AdvancedToggle:focus { background: $accent 25%; }
    """
    BINDINGS: ClassVar = [
        Binding("enter,space,left,right,h,l", "flip", "Advanced", show=False),
    ]

    class Toggled(Message):
        pass

    def __init__(self, count: int) -> None:
        super().__init__()
        self.count = count
        self.open = False

    def render(self) -> Text:
        accent = getattr(self.app.current_theme, "accent", None) or "magenta"
        text = Text()
        text.append("▾ " if self.open else "▸ ", style=f"bold {accent}")
        text.append("advanced", style=f"bold {accent}")
        text.append(f"  {self.count} more settings" if not self.open else "  hide", style="dim")
        return text

    def action_flip(self) -> None:
        self.post_message(self.Toggled())

    def on_click(self) -> None:
        self.action_flip()

    def on_focus(self) -> None:
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()


class _SettingsList(VerticalScroll, can_focus=False):
    """Scrolls, but j/k focus moves between the rows only."""


class SettingsScreen(Screen):
    TITLE = "Settings"
    BINDINGS: ClassVar = [
        Binding("escape,q", "app.pop_screen", "Back"),
        Binding("question_mark", "app.show_help", "Help", show=False),
        Binding("j,down", "app.focus_next", "Down", show=False),
        Binding("k,up", "app.focus_previous", "Up", show=False),
        Binding("h,left", "change(-1)", "← change"),
        Binding("l,right", "change(1)", "→"),
        Binding("e", "edit", "Edit config file", show=False),
        Binding("u", "undo", "Undo setting", show=False),
        Binding("L", "login", "Log in", show=False),
        Binding("O", "logout", "Log out", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._undo: list[tuple[SettingRow, Any, Any]] = []

    def compose(self) -> ComposeResult:
        cfg: Config = self.app.cfg  # type: ignore[attr-defined]
        yield Static(
            " [b]Settings[/b]  [dim]←/→ change · ↑/↓ move · saved at once[/dim]",
            classes="view-title",
        )
        with ActionBar(classes="action-bar"):
            yield Button("Log in (L)", id="btn-login")
            yield Button("Log out (O)", id="btn-logout")
            yield Button("Undo (u)", id="btn-undo")
            yield Button("Edit file (e)", id="btn-edit")
        everything = {s.label: s for _, settings in SECTIONS for s in settings}
        advanced = sum(1 for label in everything if label not in ESSENTIALS)
        with _SettingsList(id="settings"):
            yield Static(id="account", classes="section")
            yield Static("  essentials", classes="section-title")
            for label in ESSENTIALS:
                if label in everything:
                    yield SettingRow(everything[label], everything[label].current(cfg))
            yield AdvancedToggle(advanced)
            with Vertical(id="advanced"):
                for section, settings in SECTIONS:
                    rest = [s for s in settings if s.label not in ESSENTIALS]
                    if not rest:
                        continue
                    yield Static(f"  {esc(section)}", classes="section-title")
                    for setting in rest:
                        yield SettingRow(setting, setting.current(cfg))
                yield Static(f"\n  [dim]config: {esc(cfg.path)}[/dim]", id="config-path")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#advanced").display = False
        self.refresh_account()
        self.refresh_inactive()
        self.query(SettingRow).first().focus(scroll_visible=False)
        self.query_one("#settings").scroll_home(animate=False)

    @on(Button.Pressed, "#btn-login")
    def _btn_login(self) -> None:
        self.action_login()

    @on(Button.Pressed, "#btn-logout")
    def _btn_logout(self) -> None:
        self.action_logout()

    @on(Button.Pressed, "#btn-undo")
    def _btn_undo(self) -> None:
        self.action_undo()

    @on(Button.Pressed, "#btn-edit")
    def _btn_edit(self) -> None:
        self.action_edit()

    def on_advanced_toggle_toggled(self, _message: AdvancedToggle.Toggled) -> None:
        toggle = self.query_one(AdvancedToggle)
        toggle.open = not toggle.open
        self.query_one("#advanced").display = toggle.open
        toggle.refresh()
        if toggle.open:
            self.query_one("#settings").scroll_to_widget(toggle, top=True, animate=False)

    def refresh_inactive(self) -> None:
        """Notifications only come from background syncs: grey them while it is off."""
        rows = {r.setting.label: r for r in self.query(SettingRow)}
        if "notifications" in rows and "auto-sync" in rows:
            off = not rows["auto-sync"].value
            rows["notifications"].inactive = "(only with auto-sync)" if off else ""
            rows["notifications"].refresh()

    def refresh_account(self) -> None:
        cfg: Config | None = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            return
        if os.environ.get("STUDIP_ROUTER_PASSWORD"):
            state = "[b]● password from environment[/b]"
        elif auth.has_password(cfg.base_url, cfg.username):
            state = "[b]● password stored[/b]"
        else:
            state = "[yellow]○ not logged in[/yellow]"
        self.query_one("#account", Static).update(
            f"  [b]account[/b]   {esc(cfg.username)} @ {esc(cfg.base_url.split('//')[-1])}"
            f"\n            {state}"
        )

    def action_change(self, step: int) -> None:
        focused = self.focused
        if isinstance(focused, SettingRow):
            focused.action_move(step)

    def on_setting_row_changed(self, message: SettingRow.Changed) -> None:
        row, value = message.row, message.value
        setting = row.setting
        if value == "<custom>":
            self._edit_text(row)
            return
        if setting.special == "schedule":
            self._change_schedule(row, value)
            return
        if setting.parse is not None:
            self._edit_text(row)
            return
        risky = RISKY.get((setting.keys, value))
        if risky is not None:
            question, detail = risky

            def confirmed(ok: bool | None) -> None:
                if ok:
                    self._save(row, value)

            labels = (
                {
                    "yes": "Replace older version",
                    "no": "Keep both" if row.value == "version" else "Cancel",
                }
                if value == "overwrite"
                else {}
            )
            self.app.push_screen(
                ConfirmScreen(question, detail, default=False, **labels), confirmed
            )
            return
        self._save(row, value)

    def _save(self, row: SettingRow, value: Any) -> None:
        setting = row.setting
        cfg: Config | None = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            self.notify("The config file has a problem; fix it first (e).", severity="error")
            return
        try:
            previous = get_value(cfg.path, setting.keys)
            written = setting.to_config(cfg, value)
            new_cfg = set_value(cfg.path, setting.keys, written)
        except (ConfigError, OSError) as exc:
            self.notify(f"Not saved: {esc(exc)}", severity="error")
            return
        self._undo.append((row, previous, written))
        self.app.cfg = new_cfg  # type: ignore[attr-defined]
        self.app.invalidate_status(remote=setting.keys[:1] == ("server",))  # type: ignore[attr-defined]
        row.set_value(setting.current(new_cfg))
        if setting.keys[:1] == ("server",):
            self.refresh_account()
        self.notify(f"Saved {setting.label} · u undoes this change", timeout=2)
        if setting.special == "theme":
            self.app.theme = value

    def _edit_text(self, row: SettingRow) -> None:
        setting = row.setting
        cfg: Config | None = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            self.notify("The config file has a problem; fix it first (e).", severity="error")
            return

        def save(text: str | None) -> None:
            parser = setting.edit_parse or setting.parse
            if text is None or parser is None:
                return
            try:
                value = parser(text)
            except (ValueError, TypeError):
                self.notify("Enter a valid number in MB (0 means no limit).", severity="error")
                return
            self._save(row, value)

        self.app.push_screen(TextScreen(setting.label, str(row.value), setting.help), save)

    def action_undo(self) -> None:
        if not self._undo:
            self.notify("No setting changes to undo in this screen.")
            return
        cfg: Config | None = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            self.notify("The config file has a problem; fix it first (e).", severity="error")
            return
        row, previous, written = self._undo[-1]
        try:
            if get_value(cfg.path, row.setting.keys) != written:
                raise OSError("Setting changed elsewhere; reload the config first.")
            updated = set_value(cfg.path, row.setting.keys, previous)
        except (ConfigError, OSError) as exc:
            self.notify(esc(exc), severity="error")
            return
        self._undo.pop()
        self.app.cfg = updated  # type: ignore[attr-defined]
        self.app.invalidate_status(remote=row.setting.keys[:1] == ("server",))  # type: ignore[attr-defined]
        row.set_value(row.setting.current(updated))
        if row.setting.keys[:1] == ("server",):
            self.refresh_account()
        if row.setting.special == "theme":
            self.app.theme = updated.ui_theme
        self.notify(f"Restored {row.setting.label}")

    def _change_schedule(self, row: SettingRow, minutes: int) -> None:
        def apply(ok: bool | None) -> None:
            if not ok:
                return
            try:
                if minutes:
                    schedule.install(minutes, paths.profile())
                else:
                    schedule.uninstall(paths.profile())
            except (OSError, subprocess.CalledProcessError) as exc:
                self.notify(f"Auto-sync: {esc(exc)}", severity="error")
                return
            row.set_value(minutes)
            self.refresh_inactive()
            self.app.invalidate_status()  # type: ignore[attr-defined]
            self.notify("Auto-sync " + (f"every {esc(minutes)} min" if minutes else "turned off"))

        question = (
            f"Run a background sync every {esc(minutes)} minutes?"
            if minutes
            else "Turn off the background sync?"
        )
        detail = schedule.executable_warning(schedule.executable()) or ""
        self.app.push_screen(ConfirmScreen(question, detail), apply)

    def action_edit(self) -> None:
        cfg: Config | None = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            self.app.go_home()  # type: ignore[attr-defined]
            return
        with self.app.suspend():
            problem = open_in_editor(cfg.path)
        if problem:
            self.notify(esc(problem), severity="error")
        self.app.reload_config()  # type: ignore[attr-defined]
        self.app.invalidate_status(remote=True)  # type: ignore[attr-defined]
        if self.app.cfg is None:  # type: ignore[attr-defined]
            self.notify(
                f"Config now invalid: {esc(self.app.config_error)}",  # type: ignore[attr-defined]
                severity="error",
                timeout=10,
            )
            # Settings cannot work without a config, nor can the screen it was
            # opened from (sync, rules): back home, which shows the problem and
            # opens the file again with e.
            self.app.go_home()  # type: ignore[attr-defined]
            return
        self._undo.clear()
        for row in self.query(SettingRow):
            row.set_value(row.setting.current(self.app.cfg))  # type: ignore[attr-defined]
        self.refresh_account()
        self.refresh_inactive()

    def action_login(self) -> None:
        self.app.ask_password(self.refresh_account)  # type: ignore[attr-defined]

    def action_logout(self) -> None:
        cfg: Config | None = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            return

        def logout(ok: bool | None) -> None:
            if ok:
                try:
                    auth.delete_password(cfg.base_url, cfg.username)
                except auth.AuthError as exc:
                    self.notify(str(exc), severity="error")
                self.app.invalidate_status(remote=True)  # type: ignore[attr-defined]
                self.refresh_account()
                if os.environ.get("STUDIP_ROUTER_PASSWORD"):
                    self.notify(
                        "Stored password removed, but STUDIP_ROUTER_PASSWORD is still set "
                        "in this terminal.",
                        severity="warning",
                    )

        self.app.push_screen(ConfirmScreen("Remove the stored password?"), logout)
