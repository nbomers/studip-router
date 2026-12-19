"""HistoryView, DatesView, NewsView screens."""

from __future__ import annotations

import contextlib
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    OptionList,
    RichLog,
    Static,
)
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from .. import paths
from ..api import ApiError
from ..auth import AuthError
from ..dates import check_dates, upcoming_exams
from ..news import News, fetch_news, unread
from ..report import esc
from ..state import FileRecord, State, StateError
from .common import DOCUMENTS, RUNNABLE, View, clip, file_label, open_path, plural, rel
from .widgets import (
    ActionBar,
    ConfirmScreen,
    course_color,
)


def _exam_countdown(start: datetime, now: datetime) -> str:
    local_start = start.astimezone()
    if local_start <= now:
        return "[yellow]in progress[/yellow]"
    days = (local_start.date() - now.date()).days
    if days <= 0:
        return "[b]today[/b]"
    if days == 1:
        return "[b]tomorrow[/b]"
    return f"in [b]{days}[/b] days"


class HistoryView(View):
    TITLE = "What's new"
    HINT = "Newest first"
    SCOPES = ("All", "Active", "Archived")
    PAGE = 300
    BINDINGS: ClassVar = [
        Binding("f", "reveal", "Show in folder"),
        # before 0.4.2; o and r are Reorganize and Rules on the home screen
        Binding("o", "open", show=False),
        Binding("r", "reveal", show=False),
        Binding("space", "preview", "Preview" if sys.platform == "darwin" else "Open", show=False),
        Binding("i", "ignore", show=False),
        Binding("slash", "search", "Search", show=False),
        Binding("escape,q", "back", "Back"),
        Binding("g", "scope", "Courses", show=False),
        Binding("left_square_bracket", "page(-1)", "Previous", show=False),
        Binding("right_square_bracket", "page(1)", "Next", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._records: dict[str, FileRecord] = {}
        self._ignored: set[str] = set()
        self.scope = self.page = 0
        self.has_next = False

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        yield Static(id="status", classes="status")
        with ActionBar(classes="action-bar"):
            yield Button(
                "Open (Enter)" if sys.platform == "darwin" else "Open (Enter/Space)",
                variant="primary",
                id="btn-open",
            )
            yield Button("Show in folder (f)", id="btn-reveal")
            if sys.platform == "darwin":
                yield Button("Preview (Space)", id="btn-preview")
            yield Button("Never download (i)", id="btn-ignore")
            yield Button("Courses (g)", id="btn-scope")
            yield Button("Search (/)", id="btn-search")
            yield Button("Previous page", id="btn-prev")
            yield Button("Next page", id="btn-next")
        field = Input(placeholder="Search file names and paths · Esc clears", id="history-filter")
        field.display = False
        yield field
        yield DataTable(id="history", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.focus()
        self._load_rows()

    @on(Button.Pressed, "#btn-search")
    def action_search(self) -> None:
        field = self.query_one(Input)
        field.display = True
        field.focus()

    @on(Input.Changed)
    def search_changed(self) -> None:
        self.page = 0
        self._load_rows()

    @on(Input.Submitted)
    def show_results(self) -> None:
        if self._records:
            self.query_one(DataTable).focus()

    def action_back(self) -> None:
        field = self.query_one(Input)
        if field.display:
            field.display = False
            field.value = ""
            self.query_one(DataTable).focus()
        else:
            self.app.pop_screen()

    @on(Button.Pressed, "#btn-open")
    def _btn_open(self) -> None:
        self.action_open()

    @on(Button.Pressed, "#btn-reveal")
    def _btn_reveal(self) -> None:
        self.action_reveal()

    @on(Button.Pressed, "#btn-preview")
    def _btn_preview(self) -> None:
        self.action_preview()

    @on(Button.Pressed, "#btn-ignore")
    def _btn_ignore(self) -> None:
        self.action_ignore()

    @on(Button.Pressed, "#btn-scope")
    def action_scope(self) -> None:
        self.scope = (self.scope + 1) % len(self.SCOPES)
        self.page = 0
        self._load_rows()

    @on(Button.Pressed, "#btn-prev")
    def previous_page(self) -> None:
        self.action_page(-1)

    @on(Button.Pressed, "#btn-next")
    def next_page(self) -> None:
        self.action_page(1)

    def action_page(self, delta: int) -> None:
        if (delta > 0 and self.has_next) or (delta < 0 and self.page):
            self.page += delta
            self._load_rows()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("reveal", "preview", "open", "ignore"):
            return bool(self._records)
        return True

    @on(DataTable.RowHighlighted)
    def _buttons(self) -> None:
        record = self._selected_record()
        for button in self.query("#btn-open, #btn-reveal, #btn-preview, #btn-ignore"):
            button.disabled = record is None
        ignored = record and record.file_id in self._ignored
        self.query_one("#btn-ignore", Button).label = (
            "Resume sync (i)" if ignored else "Never download (i)"
        )
        self.query_one("#btn-prev", Button).disabled = not self.page
        self.query_one("#btn-next", Button).disabled = not self.has_next
        self.refresh_bindings()

    def _load_rows(self) -> None:
        table = self.query_one(DataTable)
        cursor = table.cursor_row
        table.clear(columns=True)
        self._width = self.size.width
        narrow = self._width < 90
        if narrow:
            table.add_columns("When", "File / Course · folder")
        else:
            table.add_columns("When", "Course", "File", "In")
        self._records = {}
        try:
            with State(paths.state_db()) as state:
                active = {c.id for c in self.cfg.courses.values() if not c.exclude}
                records = state.history_page(
                    active,
                    self.SCOPES[self.scope],
                    self.page * self.PAGE,
                    self.PAGE + 1,
                    self.query_one(Input).value.strip(),
                )
                self.has_next = len(records) > self.PAGE
                records = records[: self.PAGE]
                self._ignored = state.ignored_ids()
        except StateError as exc:
            self._buttons()
            self.status(f"[red]{esc(exc)}[/red]")
            return
        courses = {c.id: c for c in self.cfg.courses.values()}
        today = datetime.now().astimezone().date()
        for r in records:
            self._records[r.file_id] = r
            p = Path(r.local_path)
            try:
                synced = datetime.fromisoformat(r.synced_at).astimezone()
            except ValueError:
                synced = None
            if synced is None:
                when = r.synced_at[:10]
            elif synced.date() == today:
                when = f"today {synced:%H:%M}"
            elif (today - synced.date()).days == 1:
                when = f"yesterday {synced:%H:%M}"
            else:
                when = f"{synced:%d.%m.%Y}"
            course = courses.get(r.course_id)
            name = (course.name or course.target) if course else r.course_id
            if r.course_id not in active:
                name = "Archived · " + name
            inside = (
                rel(p.parent, self.cfg.course_dir(course))
                if course
                else rel(p.parent, self.cfg.root)
            )
            if inside == ".":
                inside = ""
            ignored = r.file_id in self._ignored
            suffix = " (ignored)" if ignored else ""
            if narrow:
                width = max(15, self._width - 22)
                context = f"{name} · {inside}" if inside else name
                table.add_row(
                    Text(when),
                    Text(
                        file_label(p.name, width - len(suffix))
                        + suffix
                        + "\n"
                        + clip(context, width)
                    ),
                    height=2,
                    key=r.file_id,
                )
                continue
            room = self._width - 27
            table.add_row(
                Text(when, style="bold" if when.startswith("today") else "dim"),
                Text(clip(name, room // 4), style=f"bold {course_color(r.course_id)}"),
                Text(
                    file_label(p.name, room // 2 - len(suffix)) + suffix,
                    style="dim" if ignored else "",
                ),
                Text(clip(inside, room // 4), style="dim"),
                key=r.file_id,
            )
        if records:
            table.move_cursor(row=min(cursor, len(records) - 1))
        table.display = bool(records)
        label = self.SCOPES[self.scope]
        self.query_one("#btn-scope", Button).label = f"{label} courses (g)"
        info = f"{label} courses · {plural(len(records), 'file')} shown"
        if self.page or self.has_next:
            info += f" · page {self.page + 1} · brackets change page"
        elif not records:
            info += (
                " · Esc clears search"
                if self.query_one(Input).value
                else " · g changes course filter"
            )
        self.status(info)
        self._buttons()

    def on_resize(self) -> None:
        if getattr(self, "_width", self.size.width) != self.size.width:
            self._load_rows()

    def _selected_record(self) -> FileRecord | None:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return self._records.get(key) if key else None

    def _selected(self) -> Path | None:
        record = self._selected_record()
        return Path(record.local_path) if record is not None else None

    def action_ignore(self) -> None:
        """Keep the local file but never download it again (toggles if already ignored)."""
        record = self._selected_record()
        if record is None:
            return
        name = Path(record.local_path).name
        try:
            with State(paths.state_db()) as state:
                if record.file_id in state.ignored_ids():
                    state.unignore(record.file_id)
                    self.notify(f"{esc(name)} will be synced again.")
                else:
                    state.ignore(record.file_id, record.course_id, record.remote_name)
                    self.notify(f"{esc(name)}: never downloaded again, even if you delete it.")
        except StateError as exc:
            self.notify(esc(exc), severity="error")
            return
        self._load_rows()

    def _run(self, *args: str) -> None:
        path = self._selected()
        if path is None:
            return
        if not path.exists():
            self.notify("The file is no longer there (moved or deleted).", severity="warning")
            return
        try:
            subprocess.Popen(
                [*args, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as exc:
            self.notify(f"Could not open the file: {esc(exc)}", severity="error")

    def _guarded_open(self, *args: str) -> None:
        path = self._selected()
        if path is None:
            return
        if path.suffix.lower() in RUNNABLE:
            # Downloads carry no quarantine flag: opening could run a program
            # uploaded to Stud.IP without any warning. Show it in the folder instead.
            self.notify(
                f"{esc(path.name)} is a program or script - not opened. Press f to show it.",
                severity="warning",
            )
            return
        if path.suffix.lower() not in DOCUMENTS:
            self.app.push_screen(
                ConfirmScreen(
                    f"Open {esc(path.name)} with its default application?",
                    "This type is not a supported document. Its application may run code. "
                    "Only open it if you trust the file. You can reveal it in its folder instead.",
                ),
                lambda ok: self._run(*args) if ok else None,
            )
            return
        self._run(*args)

    @on(DataTable.RowSelected)
    def action_open(self) -> None:
        self._guarded_open("open" if sys.platform == "darwin" else "xdg-open")

    def action_reveal(self) -> None:
        path = self._selected()
        if path is None:
            return
        if not path.exists() and not path.parent.exists():
            self.notify("The file is no longer there (moved or deleted).", severity="warning")
            return
        if problem := open_path(path if path.exists() else path.parent, reveal=path.exists()):
            self.notify(esc(problem), severity="error")

    def action_preview(self) -> None:
        if sys.platform == "darwin":
            self._guarded_open("qlmanage", "-p")
        else:
            self.action_open()


class DatesView(View):
    TITLE = "Dates"
    HINT = "changed dates and upcoming exams · Ctrl+R refreshes"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with ActionBar(classes="action-bar"):
            yield Button("Refresh", id="btn-refresh")
        yield RichLog(id="dates-log", markup=True, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load()

    @on(Button.Pressed, "#btn-refresh")
    def _btn_refresh(self) -> None:
        self.action_refresh()

    def after_login(self) -> None:
        self.action_refresh()

    def action_refresh(self) -> None:
        self.query_one(RichLog).clear()
        self.load()

    def _show_lines(self, lines: list[str]) -> None:
        log = self.query_one(RichLog)
        log.clear()
        for line in lines:
            log.write(line)

    @work(thread=True, exclusive=True)
    def load(self) -> None:
        now = datetime.now().astimezone()
        courses = [(c.id, c.name or c.target) for c in self.cfg.courses.values() if not c.exclude]
        active_ids = {cid for cid, _ in courses}
        header_lines: list[str] = []
        try:
            with State(paths.state_db()) as state:
                try:
                    with self.client() as client:
                        check_dates(client, state, self.counted(courses, lambda c: c[1]), now)
                except (ApiError, AuthError) as exc:
                    self.check_login(exc)
                    header_lines.append(f"[red]{esc(exc)}[/red] [dim](showing saved dates)[/dim]")
                changes = []
                for r in state.date_changes_since(now - timedelta(days=14)):
                    if r["course_id"] not in active_ids:
                        continue
                    try:
                        start_dt = datetime.fromisoformat(r["start"]).astimezone()
                    except ValueError:
                        continue
                    if start_dt >= now:
                        changes.append(r)
                exams = upcoming_exams(state, now, course_ids=active_ids)
        except StateError as exc:
            self.handle_worker_error(exc)
            return
        finally:
            self.idle()
        lines = list(header_lines)
        lines.append(f"[b]Changed dates[/b] ({len(changes)}) [dim]last 14 days[/dim]")
        lines += [f"  [yellow]●[/yellow] {esc(clip(r['text'], 100))}" for r in changes] or [
            "  [dim]none[/dim]"
        ]
        lines += ["", f"[b]Exams[/b] ({len(exams)})"]
        lines += [
            f"  [b]{esc(d.when())}[/b]  [{course_color(d.course_id)}]{esc(clip(d.course, 40))}[/]"
            + (f" [dim]· {esc(clip(d.location, 30))}[/dim]" if d.location else "")
            + f"  {_exam_countdown(d.start, now)}"
            + ("  [red][b]cancelled[/b][/red]" if d.cancelled else "")
            for d in exams
        ] or ["  [dim]none in Stud.IP yet[/dim]"]
        self._call(self._show_lines, lines)


class NewsView(View):
    TITLE = "Announcements"
    HINT = "Enter opens an announcement"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("a", "toggle_all", "Show all", show=False),
        Binding("x", "read_all", "All read", show=False),
        Binding("v", "pane", "List / text"),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.items: list[News] = []
        self.show_all = False
        self.marked = False  # something was marked read: home recounts once, on leaving
        self.current: int | None = None  # index shown right now
        self.moved = False  # the user moved through the list

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with ActionBar(classes="action-bar"):
            yield Button("Show all (a)", id="btn-all")
            yield Button("Mark all read (x)", id="btn-read-all")
            yield Button("List / text (v)", id="btn-pane")
            yield Button("Refresh", id="btn-refresh")
        with Horizontal():
            yield OptionList(id="news-list")
            with VerticalScroll(id="news-body"):
                yield Static("Loading…", id="news-text")
        yield Footer()

    def on_mount(self) -> None:
        self._body_open = False
        self._layout_news()
        self.query_one(OptionList).focus()
        self.load()

    @on(Button.Pressed, "#btn-all")
    def _btn_all(self) -> None:
        self.action_toggle_all()

    @on(Button.Pressed, "#btn-read-all")
    def _btn_read_all(self) -> None:
        self.action_read_all()

    @on(Button.Pressed, "#btn-pane")
    def _btn_pane(self) -> None:
        self.action_pane()

    @on(Button.Pressed, "#btn-refresh")
    def _btn_refresh(self) -> None:
        self.action_refresh()

    def after_login(self) -> None:
        self.action_refresh()

    def action_refresh(self) -> None:
        self.load()

    def on_resize(self) -> None:
        self._layout_news()

    def _layout_news(self) -> None:
        narrow = self.size.width < 70
        self.set_class(narrow, "news-narrow")
        self.query_one("#news-list").display = not narrow or not getattr(self, "_body_open", False)
        self.query_one("#news-body").display = not narrow or getattr(self, "_body_open", False)

    def action_pane(self) -> None:
        self._body_open = not self._body_open
        if self._body_open and self.current is not None:
            self._mark(self.current)
        self._layout_news()
        self.query_one("#news-body" if self._body_open else "#news-list").focus()

    def _set_news_text(self, text: str) -> None:
        self.query_one("#news-text", Static).update(text)
        self.query_one("#news-body").scroll_home(animate=False)
        if not self.items:
            self.query_one("#news-list", OptionList).clear_options().add_option(
                Option(text, disabled=True)
            )

    @work(thread=True, exclusive=True)
    def load(self) -> None:
        worker = get_current_worker()
        items: list[News] = []
        try:
            with self.client() as client:
                active = [c for c in self.cfg.courses.values() if not c.exclude]
                for c in self.counted(active, lambda c: c.name or c.target):
                    if worker.is_cancelled:
                        return
                    items += fetch_news(client, c.id, c.name or c.target)
            with State(paths.state_db()) as state:
                shown = items if self.show_all else unread(state, items)
        except (ApiError, AuthError, StateError) as exc:
            self.check_login(exc)
            self._call(self._set_news_text, f"[red]{esc(exc)}[/red]")
            return
        finally:
            self.idle()
        if not worker.is_cancelled:
            self._call(self.fill, shown)

    def fill(self, items: list[News]) -> None:
        self.items = items
        self.current = None  # a new list: nothing shown yet
        self.moved = False
        self.query_one("#btn-all", Button).label = (
            "Unread only (a)" if self.show_all else "Show all (a)"
        )
        options = self.query_one(OptionList)
        options.clear_options()
        for n in items:
            when = n.published.strftime("%d.%m.") if n.published else ""
            options.add_option(
                Option(
                    f"[dim]{esc(when)}[/dim] [b {course_color(n.course_id)}]"
                    f"{esc(clip(n.course, 18))}[/] "
                    f"{esc(clip(n.title, 40))}"
                )
            )
        self.query_one("#btn-read-all", Button).disabled = not items
        self._set_news_text(
            ("No announcements." if self.show_all else "No unread announcements. · a shows all")
            if not items
            else ""
        )
        if items:
            options.highlighted = 0

    @on(OptionList.OptionHighlighted)
    def show(self, event: OptionList.OptionHighlighted) -> None:
        if not self.items or event.option_index >= len(self.items):
            return
        n = self.items[event.option_index]
        when = n.published.strftime("%d.%m.%Y %H:%M") if n.published else ""
        self._set_news_text(
            f"[b]{esc(n.title)}[/b]\n[dim]{esc(n.course)} · {esc(when)}[/dim]\n\n{esc(n.text)}"
        )
        # Read = looked at and moved on (or Enter): the one shown when the screen
        # opens is not read just because it was first in the list.
        if (
            self.size.width >= 70
            and self.current is not None
            and self.current != event.option_index
        ):
            self._mark(self.current)
            self.moved = True
        self.current = event.option_index

    @on(OptionList.OptionSelected)
    def read(self, event: OptionList.OptionSelected) -> None:
        self._mark(event.option_index)
        if self.size.width < 70:
            self._body_open = True
            self._layout_news()
            self.query_one("#news-body").focus()

    def _mark(self, index: int) -> None:
        if index >= len(self.items):
            return
        n = self.items[index]
        try:
            with State(paths.state_db()) as state:
                state.mark_news_seen([(n.id, n.course_id)])
        except StateError:
            return
        # The home screen recounts once, on leaving: not a full fetch per cursor move.
        self.marked = True

    def on_unmount(self) -> None:
        if self.size.width >= 70 and self.moved and self.current is not None:
            self._mark(self.current)
        if self.marked:
            with contextlib.suppress(Exception):  # the app may be closing
                self.app.refresh_home(remote_changed=True)  # type: ignore[attr-defined]

    def action_read_all(self) -> None:
        if not self.items:
            return
        try:
            with State(paths.state_db()) as state:
                state.mark_news_seen([(n.id, n.course_id) for n in self.items])
        except StateError as exc:
            self.notify(esc(exc), severity="error")
            return
        self.marked = True
        self.notify(f"{plural(len(self.items), 'announcement')} marked as read.")
        if not self.show_all:
            self.load()

    def action_toggle_all(self) -> None:
        self.show_all = not self.show_all
        self.load()
