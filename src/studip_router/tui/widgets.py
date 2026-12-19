"""Dialogs shared by all TUI screens."""

from __future__ import annotations

import os
import time
from typing import Any, ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from .. import paths
from ..config import Config
from ..report import esc

# -- course colours -------------------------------------------------------------------
#
# Your own colours first: Stud.IP gives every course one of nine colour groups (the
# colours of "My courses" and the timetable). They are lightened here so they stay
# readable on a dark terminal. Courses without a group get distinct colours in the
# order of the config, so no two of your courses share one.

STUDIP_GROUP_COLORS = (
    "#9d77b5",  # 0 purple   (Stud.IP #682c8b)
    "#cc77aa",  # 1 pink     (#b02e7c)
    "#65beb9",  # 2 teal     (#129c94)
    "#f7a159",  # 3 orange   (#f26e00)
    "#59ad65",  # 4 green    (#008512)
    "#c69687",  # 5 brown    (#a85d45)
    "#a1c964",  # 6 lime     (#6ead10)
    "#e45959",  # 7 red      (#d60000)
    "#ffd47b",  # 8 yellow   (#ffbd33)
)
FALLBACK_COLORS = (
    "#61afef",
    "#c678dd",
    "#56b6c2",
    "#d19a66",
    "#e88fc9",
    "#7aa2f7",
    "#f5a97f",
    "#b4befe",
    "#94e2d5",
    "#f2cdcd",
)
# For light themes: the original Stud.IP colours and darker fallbacks, each darkened
# to a contrast of at least 4.6:1 on light grey (#efefef; WCAG AA for text is 4.5:1).
STUDIP_GROUP_COLORS_LIGHT = (
    "#682c8b",
    "#b02e7c",
    "#0e7671",
    "#b04f00",
    "#007010",
    "#8f4e3a",
    "#487209",
    "#c00000",
    "#8a5f00",
)
FALLBACK_COLORS_LIGHT = (
    "#1d69b5",
    "#8e44ad",
    "#13727e",
    "#985c27",
    "#b03a86",
    "#3557c4",
    "#a35126",
    "#5b5fc7",
    "#167767",
    "#a14d4d",
)
_groups: dict[str, int] = {}
_order: dict[str, int] = {}
_light = False


def use_light_colors(light: bool) -> None:
    """Called when the theme changes: course colours for a light or dark background."""
    global _light
    _light = light


def _colors_file():
    from .. import paths

    # One file per profile, like the state database: two universities, two sets.
    name = f"course-colors-{paths.profile()}.json" if paths.profile() else "course-colors.json"
    return paths.state_dir() / name


def set_course_order(course_ids: list[str]) -> None:
    """Courses in config order: each gets its own fallback colour."""
    _order.clear()
    _order.update({cid: i for i, cid in enumerate(course_ids)})


def load_course_groups() -> None:
    import contextlib
    import json

    with contextlib.suppress(OSError, ValueError):
        data = json.loads(_colors_file().read_text())
        if isinstance(data, dict):
            _groups.clear()
            _groups.update(
                {
                    k: v
                    for k, v in data.items()
                    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 8
                }
            )


def save_course_groups(groups: dict[str, int]) -> bool:
    """Remember Stud.IP's colour groups; True if anything changed."""
    import contextlib
    import json

    clean = {k: v for k, v in groups.items() if 0 <= v <= 8}
    if not clean or clean == _groups:
        return False
    # No clear() first: a screen drawn meanwhile must not fall back to other colours.
    for gone in set(_groups) - set(clean):
        _groups.pop(gone, None)
    _groups.update(clean)
    with contextlib.suppress(OSError):
        path = _colors_file()
        paths.private_dir(path.parent)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(clean))
        os.replace(tmp, path)  # never a half-written file
    return True


def course_color(course_id: str) -> str:
    """The colour of a course on every screen."""
    groups = STUDIP_GROUP_COLORS_LIGHT if _light else STUDIP_GROUP_COLORS
    fallback = FALLBACK_COLORS_LIGHT if _light else FALLBACK_COLORS
    if course_id in _groups:
        return groups[_groups[course_id]]
    if course_id in _order:
        return fallback[_order[course_id] % len(fallback)]
    import hashlib

    digest = hashlib.sha1(course_id.encode(), usedforsecurity=False).digest()
    return fallback[digest[0] % len(fallback)]


class ConfirmScreen(ModalScreen[bool]):
    """Yes/no question. y/Enter confirms, n/Esc cancels.

    Enter right after the dialog opened is ignored: a double Enter (one to start,
    one by accident) must not confirm before the summary could be read.
    """

    BINDINGS: ClassVar = [
        Binding("y", "answer(True)", "Yes"),
        Binding("enter", "enter", "Confirm", show=False),
        Binding("n,escape", "answer(False)", "No"),
        Binding("p", "review_plan", show=False),
        Binding("pagedown", "scroll_detail('page_down')", show=False),
        Binding("pageup", "scroll_detail('page_up')", show=False),
        Binding("home", "scroll_detail('home')", show=False),
        Binding("end", "scroll_detail('end')", show=False),
    ]
    ENTER_DELAY = 0.4  # seconds

    def __init__(
        self,
        question: str,
        detail: str = "",
        *,
        default: bool = True,
        yes: str = "Yes",
        no: str = "No",
        review: str = "",
    ) -> None:
        super().__init__()
        self.yes, self.no, self.review = yes, no, review
        self.question = question
        self.detail = detail
        self.default = default  # what Enter answers; False for risky questions
        self._opened = time.monotonic()

    def _too_early(self) -> bool:
        return time.monotonic() - self._opened < self.ENTER_DELAY

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question, classes="question")
            if self.detail:
                with VerticalScroll(id="confirm-scroll"):
                    yield Static(self.detail, classes="detail")
            with Horizontal(classes="buttons"):
                if self.review:
                    yield Button(self.review, id="review")
                yield Button(
                    f"{self.yes} (y)",
                    variant="primary" if self.default else "default",
                    id="yes",
                )
                yield Button(
                    f"{self.no} (n)",
                    variant="default" if self.default else "primary",
                    id="no",
                )

    def on_mount(self) -> None:
        self._opened = time.monotonic()
        self.query_one("#yes" if self.default else "#no", Button).focus()

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "review":
            self.action_review_plan()
            return
        if event.button.id == "yes" and self._too_early():
            return
        self.dismiss(event.button.id == "yes")

    def action_enter(self) -> None:
        if not self._too_early():
            self.dismiss(self.default)

    def action_scroll_detail(self, where: str) -> None:
        if self.detail:
            pane = self.query_one("#confirm-scroll", VerticalScroll)
            getattr(pane, f"scroll_{where}")()

    def action_review_plan(self) -> None:
        if self.review:
            self.dismiss(None)

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


class PasswordScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, cfg: Config, error: str = "") -> None:
        super().__init__()
        self.cfg = cfg
        self.error = error

    def compose(self) -> ComposeResult:
        from textual.widgets import Footer

        from .. import auth

        where = (
            "stored in your OS keychain"
            if auth.keychain_problem() is None
            else "used for this session only (no OS keychain)"
        )
        with Vertical(classes="dialog"):
            yield Label(f"Password for [b]{esc(self.cfg.username)}[/b]")
            yield Label(f"{esc(self.cfg.base_url)} · {where}", classes="dim")
            if self.error:
                yield Label(self.error, classes="error")
            yield Input(password=True, placeholder="password", id="password")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Log in", variant="primary", id="ok")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#password", Input).focus()

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value or None)

    @on(Button.Pressed, "#ok")
    def ok_pressed(self) -> None:
        self.dismiss(self.query_one("#password", Input).value or None)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class TextScreen(ModalScreen[str | None]):
    """Edit one line of text; Enter saves, Esc cancels."""

    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, value: str, detail: str = "") -> None:
        super().__init__()
        self.title_text = title
        self.value = value
        self.detail = detail

    def compose(self) -> ComposeResult:
        from textual.widgets import Footer

        with Vertical(classes="dialog"):
            yield Label(f"[b]{self.title_text}[/b]")
            if self.detail:
                yield Label(self.detail, classes="dim")
            yield Input(self.value, id="text")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", variant="primary", id="ok")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#text", Input).focus()

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    @on(Button.Pressed, "#ok")
    def ok_pressed(self) -> None:
        self.dismiss(self.query_one("#text", Input).value.strip() or None)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ReportScreen(ModalScreen[None]):
    """A text to check and edit, then copy or open as a GitHub issue in the browser.

    Nothing is sent from here: the browser shows a prefilled new issue, you submit it.
    """

    BINDINGS: ClassVar = [
        Binding("escape", "close", "Close"),
        # priority: the text area has the focus and uses ctrl+y for "redo"
        Binding("ctrl+y", "copy", "Copy text", priority=True),
        Binding("ctrl+o", "open", "Open new issue", priority=True),
    ]

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self.issue_title = title
        self.body = body

    def compose(self) -> ComposeResult:
        from textual.widgets import Footer, TextArea

        with Vertical(classes="dialog report"):
            yield Label("[b]Report a file sorted into the wrong folder[/b]")
            yield Static(
                "Check the text and fill in where it should go. Remove names of people. "
                "Nothing is sent automatically.",
                classes="detail",
            )
            yield TextArea(self.body, id="report-body")
            with Horizontal(classes="buttons"):
                yield Button("Close", id="close")
                yield Button("Copy", id="copy")
                yield Button("Open GitHub issue", variant="primary", id="open")
        yield Footer()

    def _text(self) -> str:
        from textual.widgets import TextArea

        return self.query_one("#report-body", TextArea).text

    @on(Button.Pressed, "#copy")
    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self._text())
        self.notify("Copied (in terminals that allow it; otherwise select the text).")

    @on(Button.Pressed, "#open")
    def action_open(self) -> None:
        import webbrowser

        from ..sorting_report import issue_url

        if not webbrowser.open(issue_url(self.issue_title, self._text())):
            self.notify("No browser found; Copy / Ctrl+Y copies the text.", severity="warning")

    @on(Button.Pressed, "#close")
    def action_close(self) -> None:
        self.dismiss(None)


class DetailScreen(ModalScreen[None]):
    """Scrollable full text; copy does not shorten paths or interpret markup."""

    BINDINGS: ClassVar = [
        Binding("escape,q", "close", "Close"),
        Binding("ctrl+y", "copy", "Copy", priority=True),
    ]

    def __init__(self, body: str) -> None:
        super().__init__()
        from ..api import _clean

        self.body = _clean(body)

    def compose(self) -> ComposeResult:
        from textual.widgets import Footer

        with Vertical(classes="dialog help"):
            with VerticalScroll(id="detail-scroll"):
                yield Static(self.body, markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Copy", id="copy")
                yield Button("Close", variant="primary", id="close")
        yield Footer()

    @on(Button.Pressed, "#copy")
    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self.body)
        self.notify("Copied (if your terminal permits clipboard access).")

    @on(Button.Pressed, "#close")
    def action_close(self) -> None:
        self.dismiss(None)


class ChoiceScreen(ModalScreen[Any]):
    """Pick one of several values; j/k or arrows, Enter selects, Esc cancels."""

    BINDINGS: ClassVar = [
        Binding("escape", "cancel", "Cancel"),
        Binding("j", "down", show=False),
        Binding("k", "up", show=False),
    ]

    def __init__(self, title: str, choices: list[tuple[Any, str]], detail: str = "") -> None:
        super().__init__()
        self.title_text = title
        self.choices = choices
        self.detail = detail

    def compose(self) -> ComposeResult:
        from textual.widgets import Footer

        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="question")
            if self.detail:
                yield Static(self.detail, classes="detail")
            yield OptionList(*[Option(label) for _, label in self.choices], id="choices")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    @on(OptionList.OptionSelected)
    def selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.choices[event.option_index][0])

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_down(self) -> None:
        self.query_one(OptionList).action_cursor_down()

    def action_up(self) -> None:
        self.query_one(OptionList).action_cursor_up()


HELP = """\
[b]Everywhere[/b]
  ↑ ↓  or  j k     move / scroll
  Tab / Shift+Tab  jump between fields and buttons
  Enter            open / edit selected item (or confirm button)
  Esc              go back / close dialog
  Ctrl+R           reload from Stud.IP
  ,                settings
  ?                this help

[b]Home[/b]
  Enter  do the suggested step     f  open your course folder
  s  sync          p  preview
  w  what's new    r  rules
  a  announcements o  reorganize (u undo)
  t  dates         m  merge slides
  c  courses       d  doctor
  n  new semester  +  more / fewer

[b]Lists & Views[/b]
  Space      tick / untick or toggle setting
  a          show all (semesters, read announcements)
  x          announcements: mark all read
             courses: remove one gone from Stud.IP
             your rules: delete selected rule
  f          what's new / courses: show in file manager
  +          preview: add a rule for files like this one
  b          preview: report a file sorted wrong (you send it)
  d          preview / reorganize: full paths and details (Ctrl+Y copies)
  /          filter the preview only. Sync still applies to all changes.
  [ / ]      preview or history: previous / next page
  /          history: search file names and paths
  g          history: all / active / archived courses
  v          preview: show / hide skipped files
             announcements: switch list / text on small screens
  i          preview / what's new: never download (again: download it)
  w          rules: add ticked suggestions
  p          rules: saved files in default folders
  t          your rules: test with an example
  b / m      merge slides: build selected course / all courses
  u          settings / reorganize: undo last change
  e          settings: open config file in text editor
  L / O      settings: log in / log out
  ← →        settings: change value (saved at once)
  Enter      size limit: enter custom MB value

[b]Setup[/b]
  ↓ / ↑      move between address field and university list
  r          course step: rename the new folder of a course
  a          course step: tick all / none
"""


class HelpScreen(ModalScreen[None]):
    BINDINGS: ClassVar = [Binding("escape,q,question_mark", "dismiss_help", "Close")]

    def compose(self) -> ComposeResult:
        from textual.widgets import Footer

        with Vertical(classes="dialog help"):
            with VerticalScroll(id="help-scroll"):
                yield Static(HELP)
            with Horizontal(classes="buttons"):
                yield Button("Close", variant="primary", id="close")
        yield Footer()

    @on(Button.Pressed, "#close")
    def action_dismiss_help(self) -> None:
        self.dismiss(None)


class ActionBar(Horizontal):
    """Keep up to three commands in view. Overflow uses the same button handlers."""

    def on_mount(self) -> None:
        self.more = Button("More…", classes="overflow")
        self.mount(self.more)
        for button in self.query(Button):
            if button is not self.more:
                self.watch(button, "label", self.reflow, init=False)
                self.watch(button, "disabled", self.reflow, init=False)
        self.call_after_refresh(self.reflow)

    def on_resize(self) -> None:
        self.reflow()

    def reflow(self) -> None:
        from rich.cells import cell_len

        if not hasattr(self, "more"):
            return
        buttons = []
        for b in self.query(Button):
            if b is self.more:
                continue
            if b.disabled:
                b.display = False
            else:
                buttons.append(b)
        self.more.styles.width = 9
        remaining = self.content_size.width
        overflow = False
        for index, button in enumerate(buttons):
            width = max(6, cell_len(str(button.label)) + 4) + 1
            button.styles.width = width - 1
            reserve = 10 if index < len(buttons) - 1 else 0
            overflow = overflow or index >= 3 or width + reserve > remaining
            button.display = not overflow
            remaining -= width
        self.more.display = overflow
        self.styles.height = 2 if buttons else 0

    @on(Button.Pressed, ".overflow")
    def open_menu(self, event: Button.Pressed) -> None:
        event.stop()
        choices = [
            (b, str(b.label)) for b in self.query(Button) if not b.display and not b.disabled
        ]
        if choices:
            self.app.push_screen(ChoiceScreen("More actions", choices), self.selected)
        else:
            self.notify("No other actions available.")

    def selected(self, button: Button | None) -> None:
        if button and not button.disabled:
            self.screen.post_message(Button.Pressed(button))
