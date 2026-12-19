"""ReorganizeView, MergeView, DoctorView screens."""

from __future__ import annotations

from typing import ClassVar

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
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
    ActionBar,
    ChoiceScreen,
    ConfirmScreen,
    DetailScreen,
    course_color,
)


class ReorganizeView(View):
    TITLE = "Reorganize"
    HINT = "Review local moves before applying"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("s", "apply", "Move files", show=False),
        Binding("d", "details", "Details", show=False),
        Binding("u", "undo", "Undo last", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.moves: list[Move] = []
        self._working = False

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        yield Static("Checking files…", id="status", classes="status")
        with ActionBar(classes="action-bar"):
            yield Button("Move files (s)", variant="primary", id="btn-apply")
            yield Button("Details (d)", id="btn-details")
            yield Button("Undo last (u)", id="btn-undo")
            yield Button("Refresh", id="btn-refresh")
        yield DataTable(id="moves", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Status", "Now", "→ Moves to")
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
        self.moves = sorted(moves, key=lambda move: not move.problem)
        table = self.query_one(DataTable)
        table.clear()
        for m in self.moves:
            width = max(13, min(42, (self.size.width - 18) // 2))
            table.add_row(
                Text("! Blocked" if m.problem else "Ready", style="bold" if m.problem else ""),
                Text(clip(rel(m.src, self.cfg.root), width), style="dim"),
                Text(clip(rel(m.dst, self.cfg.root), width)),
            )
        ok = sum(1 for m in self.moves if not m.problem)
        table.display = bool(self.moves)
        self.query_one("#btn-apply", Button).disabled = ok == 0
        self.query_one("#btn-details", Button).disabled = not self.moves
        blocked = len(self.moves) - ok
        summary = f"[b]{ok} movable · {blocked} blocked[/b]"
        if blocked:
            summary += f"\n! {esc(self.moves[0].src.name)} · {esc(self.moves[0].problem)}"
        self.status(summary if self.moves else "✓ Everything is in place.")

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

        self.app.push_screen(ConfirmScreen(f"Move {plural(ok, 'file')}?", "Undo with u."), apply)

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
            f"Moved {plural(done, 'file')}" + (f", {len(failed)} failed" if failed else ""),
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
        blocked = [s for s in steps if s.problem]
        detail = "\n".join(f"{esc(s.dst)} · {esc(s.problem)}" for s in blocked)
        if not actionable and blocked:
            self.status(f"! Undo blocked · {detail}")
            return
        if run_id is None or not actionable:
            self.notify("No earlier moves to undo.")
            return

        def undo(ok: bool | None) -> None:
            if ok:
                self._run_undo(run_id, steps)

        self.app.push_screen(
            ConfirmScreen(f"Move {plural(len(actionable), 'file')} back?", detail), undo
        )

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
        self._call(self.notify, f"Moved {plural(n, 'file')} back.")
        self._call(self.app.refresh_home)  # type: ignore[attr-defined]
        self._call(self.load_moves)


class MergeView(View):
    """Set up and run slide merging per course, without touching the config file."""

    TITLE = "Merge slides"
    HINT = "One PDF per course"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("enter", "choose", "Choose folder", show=False),
        Binding("m", "merge", "Merge all", show=False),
        Binding("b", "merge_selected", "Build selected", show=False),
    ]
    OUTPUT = "All slides.pdf"

    def __init__(self) -> None:
        super().__init__()
        self.courses: list = []
        self.results: dict[str, MergeOutcome] = {}

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        yield Static(id="status", classes="status")
        with ActionBar(classes="action-bar"):
            yield Button("Choose folder (Enter)", variant="primary", id="btn-choose")
            yield Button("Build selected (b)", id="btn-selected")
            yield Button("Build all (m)", id="btn-merge")
        yield DataTable(id="merges", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.focus()
        self.fill()  # merging writes files: only on "m" (and after each sync)

    @on(Button.Pressed, "#btn-choose")
    def _btn_choose(self) -> None:
        self.action_choose()

    @on(Button.Pressed, "#btn-merge")
    def _btn_merge(self) -> None:
        self.action_merge()

    @on(Button.Pressed, "#btn-selected")
    def action_merge_selected(self) -> None:
        if (course := self._selected()) and course.merge:
            self.run_merge(course.id)

    @on(DataTable.RowHighlighted)
    def _output(self) -> None:
        course = self._selected()
        self.query_one("#btn-selected", Button).disabled = not course or not course.merge
        on = sum(1 for c in self.courses if c.merge)
        text = f"{plural(on, 'course')} configured · automatic after sync"
        if course and course.merge:
            path = self.cfg.course_dir(course) / course.merge.source / course.merge.output
            text += f"\n→ {esc(short_path(str(path)))}"
            if result := self.results.get(course.id):
                text += (
                    f"\n{'✓ Written' if result.written else 'Not written'} · {esc(result.reason)}"
                )
        self.status(text if self.courses else "No active courses. Set up Courses first.")

    def fill(self, new_results: dict[str, MergeOutcome] | None = None) -> None:
        if new_results:
            self.results.update(new_results)
        self.courses = [c for c in self.cfg.courses.values() if not c.exclude]
        table = self.query_one(DataTable)
        cursor = table.cursor_row
        self._width = self.size.width
        narrow = self._width < 92
        table.clear(columns=True)
        if narrow:
            table.add_columns("Course", "Slides → PDF / last result")
        else:
            table.add_columns("Course", "Slides from", "→ One PDF", "Last run")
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
                    style="bold" if result.written else "dim",
                )
            if narrow:
                width = max(12, self._width - 24)
                label = f"{source.plain} → {output.plain}" if c.merge else source.plain
                table.add_row(
                    Text(clip(c.name or c.target, 16), style=course_color(c.id)),
                    Text(clip(label, width) + "\n" + clip(last.plain, width)),
                    height=2,
                )
            else:
                width = (self._width - 11) // 4
                table.add_row(
                    Text(clip(c.name or c.target, width), style=course_color(c.id)),
                    Text(clip(source.plain, width)),
                    Text(clip(output.plain, width)),
                    Text(clip(last.plain, width)),
                )
        if self.courses:
            table.move_cursor(row=min(cursor, len(self.courses) - 1))
        on = sum(1 for c in self.courses if c.merge)
        self.query_one("#btn-merge", Button).disabled = on == 0
        self._output()

    def on_resize(self) -> None:
        if getattr(self, "_width", self.size.width) != self.size.width:
            self.fill()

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
                self.run_merge(course.id)

        self.app.push_screen(
            ChoiceScreen(
                f"Slides of “{esc(clip(course.name or course.target, 40))}”",
                choices,
                "Build this course only · "
                f"[b]{esc(course.merge.output if course.merge else self.OUTPUT)}[/b], "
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
    def run_merge(self, course_id: str | None = None) -> None:
        cfg = self.cfg
        todo = [
            c
            for c in cfg.courses.values()
            if c.merge and not c.exclude and (course_id is None or c.id == course_id)
        ]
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
        Binding("ctrl+y", "copy", "Copy", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._plain_report = ""

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with ActionBar(classes="action-bar"):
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
            "[b]✓ [b]All checks passed[/b][/b]"
            if not counts["fail"] and not counts["warn"]
            else " · ".join(
                part
                for part in (
                    f"[red][b]{counts['fail']} failed[/b][/red]" if counts["fail"] else "",
                    f"! {plural(counts['warn'], 'warning')}" if counts["warn"] else "",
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
