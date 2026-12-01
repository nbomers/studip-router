"""ReorganizeView, MergeView, DoctorView screens."""

from __future__ import annotations

from typing import ClassVar

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    RichLog,
    Static,
)

from .. import doctor, paths
from ..config import ConfigError
from ..config_edit import set_course
from ..fsutil import Locked
from ..reorganize import (
    Move,
    UndoStep,
    apply_reorganize,
    apply_undo,
    plan_reorganize,
    plan_undo,
)
from ..report import esc
from ..state import State, StateError
from ..suggest import (
    local_category_dirs,
    local_subdirs,
)
from ..sync import (
    MergeOutcome,
    run_merges,
)
from .common import NO_MERGE, View, clip, plural, rel, short_path
from .widgets import (
    ChoiceScreen,
    ConfirmScreen,
    DetailScreen,
    course_color,
)


class ReorganizeView(View):
    TITLE = "Reorganize"
    HINT = "s moves files · Enter/d details · u undoes last move"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("s", "apply", "Move files"),
        Binding("d", "details", "Details"),
        Binding("u", "undo", "Undo last"),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.moves: list[Move] = []
        self._working = False

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        yield Static("Checking files…", id="status", classes="status")
        with Horizontal(classes="action-bar"):
            yield Button("Move files (s)", variant="primary", id="btn-apply")
            yield Button("Details (d)", id="btn-details")
            yield Button("Undo last (u)", id="btn-undo")
            yield Button("Refresh", id="btn-refresh")
        yield DataTable(id="moves", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Now", "→ Moves to", "Problem")
        table.focus()
        self.load_moves()

    @on(Button.Pressed, "#btn-apply")
    def _btn_apply(self) -> None:
        self.action_apply()

    @on(Button.Pressed, "#btn-details")
    def _btn_details(self) -> None:
        self.action_details()

    @on(Button.Pressed, "#btn-undo")
    def _btn_undo(self) -> None:
        self.action_undo()

    @on(Button.Pressed, "#btn-refresh")
    def _btn_refresh(self) -> None:
        self.action_refresh()

    def action_refresh(self) -> None:
        if not self._working:
            self.load_moves()

    @work(thread=True, exclusive=True)
    def load_moves(self) -> None:
        self._working = True
        self.busy(text="Checking synced files against your rules…")
        try:
            with State(paths.state_db()) as state:
                moves = plan_reorganize(self.cfg, state)
        except StateError as exc:
            self.handle_worker_error(exc)
            return
        finally:
            self._working = False
            self.idle()
        self._call(self._show_moves, moves)

    def _show_moves(self, moves: list[Move]) -> None:
        self.moves = moves
        table = self.query_one(DataTable)
        table.clear()
        for m in self.moves:
            table.add_row(
                Text(clip(rel(m.src, self.cfg.root), 45), style="dim"),
                Text(clip(rel(m.dst, self.cfg.root), 45)),
                Text(clip(m.problem, 30), style="yellow"),
            )
        ok = sum(1 for m in self.moves if not m.problem)
        table.display = bool(self.moves)
        self.query_one("#btn-apply", Button).disabled = ok == 0
        self.query_one("#btn-details", Button).disabled = not self.moves
        self.status(
            f"{plural(ok, 'file')} can move - [b]s[/b] moves them · "
            "[b]Enter[/b] details [dim](u undoes)[/dim]"
            if ok
            else "[green]✓ [b]Everything is in place.[/b][/green]  "
            "[dim]u undoes the last move[/dim]"
        )

    @on(DataTable.RowSelected)
    def action_details(self) -> None:
        table = self.query_one(DataTable)
        if not self.moves or table.cursor_row >= len(self.moves):
            return
        m = self.moves[table.cursor_row]
        body = f"Now:      {m.src}\nMoves to: {m.dst}\nProblem:  {m.problem or 'none'}"
        self.app.push_screen(DetailScreen(body))

    def action_apply(self) -> None:
        if self._working:
            return
        ok = sum(1 for m in self.moves if not m.problem)
        if not ok:
            return

        def apply(confirmed: bool | None) -> None:
            if confirmed:
                self._run_apply(list(self.moves))

        self.app.push_screen(ConfirmScreen(f"Move {ok} file(s)?", "Undo with u."), apply)

    @work(thread=True, exclusive=True)
    def _run_apply(self, moves: list[Move]) -> None:
        self._working = True
        self.busy(text="Moving files…")
        try:
            with State(paths.state_db()) as state:
                done, failed = apply_reorganize(moves, state)
        except Locked:
            self._call(
                self.notify,
                "Another sync or reorganize is running right now. Try again in a moment.",
                severity="warning",
            )
            return
        except (StateError, OSError) as exc:
            self._call(self.notify, esc(self.short_paths(str(exc))), severity="error")
            return
        finally:
            self._working = False
            self.idle()
        self._call(
            self.notify,
            f"Moved {done} file(s)" + (f", {len(failed)} failed" if failed else ""),
        )
        self._call(self.app.refresh_home)  # type: ignore[attr-defined]
        self._call(self.load_moves)

    def action_undo(self) -> None:
        if self._working:
            return
        self._prepare_undo()

    @work(thread=True, exclusive=True)
    def _prepare_undo(self) -> None:
        self._working = True
        self.busy(text="Checking last reorganize run…")
        try:
            with State(paths.state_db()) as state:
                run_id, steps = plan_undo(state)
        except StateError as exc:
            self.handle_worker_error(exc)
            return
        finally:
            self._working = False
            self.idle()
        self._call(self._confirm_undo, run_id, steps)

    def _confirm_undo(self, run_id: int | None, steps: list[UndoStep]) -> None:
        actionable = [s for s in steps if s.op in ("move", "unlink-hardlink") and not s.problem]
        if run_id is None or not actionable:
            self.notify("Nothing to undo.")
            return

        def undo(ok: bool | None) -> None:
            if ok:
                self._run_undo(run_id, steps)

        self.app.push_screen(ConfirmScreen(f"Move {len(actionable)} file(s) back?"), undo)

    @work(thread=True, exclusive=True)
    def _run_undo(self, run_id: int, steps: list[UndoStep]) -> None:
        self._working = True
        self.busy(text="Moving files back…")
        try:
            with State(paths.state_db()) as state:
                n = apply_undo(state, run_id, steps)
        except Locked:
            self._call(
                self.notify,
                "Another sync or reorganize is running right now. Try again in a moment.",
                severity="warning",
            )
            return
        except (StateError, OSError) as exc:
            self._call(self.notify, esc(self.short_paths(str(exc))), severity="error")
            return
        finally:
            self._working = False
            self.idle()
        self._call(self.notify, f"Moved {n} file(s) back.")
        self._call(self.app.refresh_home)  # type: ignore[attr-defined]
        self._call(self.load_moves)


class MergeView(View):
    """Set up and run slide merging per course, without touching the config file."""

    TITLE = "Merge slides"
    HINT = "Enter choose the slides folder · m merge now"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("enter", "choose", "Choose folder"),
        Binding("m", "merge", "Merge now"),
    ]
    OUTPUT = "All slides.pdf"

    def __init__(self) -> None:
        super().__init__()
        self.courses: list = []
        self.results: dict[str, MergeOutcome] = {}

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        yield Static(id="status", classes="status")
        with Horizontal(classes="action-bar"):
            yield Button("Choose folder (Enter)", variant="primary", id="btn-choose")
            yield Button("Merge now (m)", id="btn-merge")
        yield DataTable(id="merges", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Course", "Slides from", "→ One PDF", "Last run")
        table.focus()
        self.fill()  # merging writes files: only on "m" (and after each sync)

    @on(Button.Pressed, "#btn-choose")
    def _btn_choose(self) -> None:
        self.action_choose()

    @on(Button.Pressed, "#btn-merge")
    def _btn_merge(self) -> None:
        self.action_merge()

    def fill(self, new_results: dict[str, MergeOutcome] | None = None) -> None:
        if new_results:
            self.results.update(new_results)
        self.courses = [c for c in self.cfg.courses.values() if not c.exclude]
        table = self.query_one(DataTable)
        cursor = table.cursor_row
        table.clear()
        for c in self.courses:
            result = self.results.get(c.id)
            if c.merge is None:
                source, output = Text("Enter: choose", style="yellow dim"), Text("")
            else:
                source = Text(clip(c.merge.source, 30), style="bold")
                output = Text(clip(c.merge.output, 30))
            last = Text("")
            if result is not None:
                last = Text(
                    ("✓ " if result.written else "◎ ") + clip(result.reason, 40),
                    style="green" if result.written else "dim",
                )
            table.add_row(
                Text(clip(c.name or c.target, 36), style=course_color(c.id)), source, output, last
            )
        if self.courses:
            table.move_cursor(row=min(cursor, len(self.courses) - 1))
        on = sum(1 for c in self.courses if c.merge)
        self.query_one("#btn-merge", Button).disabled = on == 0
        self.status(
            f"{plural(on, 'course')} merged into one PDF "
            f"[dim]of {len(self.courses)} - after each sync too[/dim]\n"
            "[b]Enter[/b] chooses a course's slides folder, [b]m[/b] merges now"
            if self.courses
            else "No courses set up yet - Courses on the home screen."
        )

    def _selected(self):
        table = self.query_one(DataTable)
        if not self.courses or table.cursor_row >= len(self.courses):
            return None
        return self.courses[table.cursor_row]

    @on(DataTable.RowSelected)
    def action_choose(self) -> None:
        course = self._selected()
        if course is None:
            return
        subdirs = local_subdirs(self.cfg.course_dir(course))
        slides = local_category_dirs(subdirs, "slides")
        ordered = slides + [d for d in subdirs if d not in slides]
        choices: list[tuple[str, str]] = [
            (d, f"{esc(d)}  [dim](slides)[/dim]" if d in slides else esc(d)) for d in ordered
        ]
        if course.merge is not None:
            choices.append((NO_MERGE, "[dim]don't merge this course[/dim]"))
        if not choices:
            self.notify("This course folder has no subfolders yet - sync first.")
            return

        def chosen(source: str | None) -> None:
            if source is None:
                return
            value = (
                None
                if source == NO_MERGE
                else {
                    "source": source,
                    "output": course.merge.output if course.merge else self.OUTPUT,
                }
            )
            try:
                self.app.cfg = set_course(self.cfg.path, course.id, merge=value)  # type: ignore[attr-defined]
            except (ConfigError, OSError) as exc:
                self.notify(f"Not saved: {esc(exc)}", severity="error")
                return
            self.results.pop(course.id, None)
            self.fill()
            if value is not None:
                self.action_merge()

        self.app.push_screen(
            ChoiceScreen(
                f"Slides of “{esc(clip(course.name or course.target, 40))}”",
                choices,
                f"Every PDF in this folder goes into [b]{esc(self.OUTPUT)}[/b] there, "
                "in file name order. Your files stay as they are.",
            ),
            chosen,
        )

    def action_merge(self) -> None:
        todo = [c for c in self.cfg.courses.values() if c.merge and not c.exclude]
        if not todo:
            self.notify("Choose a slides folder first (Enter on a course).")
            return
        self.run_merge()

    @work(thread=True, exclusive=True)
    def run_merge(self) -> None:
        cfg = self.cfg
        todo = [c for c in cfg.courses.values() if c.merge and not c.exclude]
        collected: dict[str, MergeOutcome] = {}
        try:
            with State(paths.state_db()) as state:
                for course in self.counted(todo, lambda c: c.name or c.target):
                    for result in run_merges(cfg, state, [course]):
                        collected[course.id] = result
        except (StateError, OSError) as exc:
            self._call(self.notify, esc(self.short_paths(str(exc))), severity="error")
            return
        finally:
            self.idle()
        self._call(self.fill, collected)


class DoctorView(View):
    TITLE = "Doctor"
    HINT = "Ctrl+Y copy report · Ctrl+R refresh"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("ctrl+y", "copy", "Copy"),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._plain_report = ""

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with Horizontal(classes="action-bar"):
            yield Button("Copy report (Ctrl+Y)", id="btn-copy")
            yield Button("Refresh", id="btn-refresh")
        yield RichLog(id="doctor-log", markup=True, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        self.run_checks()

    @on(Button.Pressed, "#btn-copy")
    def _btn_copy(self) -> None:
        self.action_copy()

    @on(Button.Pressed, "#btn-refresh")
    def _btn_refresh(self) -> None:
        self.action_refresh()

    def action_copy(self) -> None:
        if not self._plain_report:
            self.notify("Still running checks…")
            return
        self.app.copy_to_clipboard(self._plain_report)
        self.notify("Doctor report copied to clipboard.")

    def action_refresh(self) -> None:
        self.query_one(RichLog).clear()
        self.run_checks()

    def _show_lines(self, lines: list[str], plain: str) -> None:
        self._plain_report = plain
        log = self.query_one(RichLog)
        log.clear()
        for line in lines:
            log.write(line)

    @work(thread=True, exclusive=True)
    def run_checks(self) -> None:
        marks = {
            "ok": "[green]✓[/green]",
            "info": "[blue]i[/blue]",
            "warn": "[yellow]![/yellow]",
            "fail": "[red]✗[/red]",
        }
        plain_marks = {"ok": "OK", "info": "INFO", "warn": "WARN", "fail": "FAIL"}
        self.busy(text="Running diagnostics…")
        try:
            checks = list(doctor.run_checks())
        finally:
            self.idle()
        rank = {"fail": 0, "warn": 1, "info": 2, "ok": 3}
        counts = {level: sum(1 for c in checks if c.level == level) for level in rank}
        summary = (
            "[green]✓ [b]All checks passed[/b][/green]"
            if not counts["fail"] and not counts["warn"]
            else " · ".join(
                part
                for part in (
                    f"[red][b]{counts['fail']} failed[/b][/red]" if counts["fail"] else "",
                    f"[yellow][b]{counts['warn']} warning(s)[/b][/yellow]"
                    if counts["warn"]
                    else "",
                    f"[b]{counts['ok']}[/b] ok",
                )
                if part
            )
        )
        lines = [summary, ""]
        plain_lines = [
            f"[{plain_marks.get(c.level, c.level)}] {c.name}: {short_path(c.detail)}"
            for c in sorted(checks, key=lambda c: rank.get(c.level, 9))
        ]
        # course folders that are fine: one line instead of one per course
        ok_courses = [c for c in checks if c.level == "ok" and c.name.startswith("course ")]
        for check in sorted(checks, key=lambda c: rank.get(c.level, 9)):
            if check in ok_courses:
                if check is ok_courses[0]:
                    names = ", ".join(c.name.removeprefix("course ") for c in ok_courses)
                    lines.append(
                        f"{marks['ok']} [b]{len(ok_courses)} course folders[/b]  "
                        f"[dim]{esc(clip(names, 90))}[/dim]"
                    )
                continue
            detail = short_path(check.detail)
            if check.level == "ok":
                detail = clip(detail, 90)
            dim = check.level in ("ok", "info")
            lines.append(
                f"{marks[check.level]} [b]{esc(check.name)}[/b]  "
                + (f"[dim]{esc(detail)}[/dim]" if dim else esc(detail))
            )
        self._call(self._show_lines, lines, "\n".join(plain_lines))
