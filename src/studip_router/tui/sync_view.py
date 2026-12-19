"""SyncView screens."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from itertools import islice
from pathlib import Path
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
    Input,
    ProgressBar,
    RichLog,
    Static,
)

from .. import paths
from ..api import ApiError
from ..auth import AuthError
from ..config import Config
from ..dates import Change, check_dates
from ..fsutil import Locked
from ..planner import Action, CoursePlan, Kind, SkipReason, exclusion_detail
from ..reorganize import (
    pending_moves,
)
from ..report import STYLE, SYMBOL, esc, reorganize_hint, unlocked_lines
from ..sorting_report import report_text
from ..state import State, StateError
from ..sync import (
    SyncPlan,
    build_plan,
    execute_plan,
)
from .common import (
    View,
    _names,
    clip,
    course_status,
    course_warnings,
    file_label,
    is_default_routed,
    is_program,
    open_path,
    plan_summary,
    plan_summary_short,
    planned_label,
    plural,
    rel,
    skipped_reasons,
    why,
)
from .file_rule import choose_rule
from .widgets import (
    ActionBar,
    ConfirmScreen,
    DetailScreen,
    ReportScreen,
    course_color,
)

EXCLUSIONS = {SkipReason.EXCLUDED.value, SkipReason.TOO_LARGE.value}


def size_text(size: int) -> str:
    if size < 1024:
        return f"{size} bytes"
    if size < 1024**2:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024**2:.1f} MB"


@dataclass
class _Preview:
    rows: list[tuple[CoursePlan, Action]]
    visible_rows: int
    course_count: int
    course_count_with_skipped: int
    skipped: dict[str, int]
    problems: int
    programs: int
    default_count: int
    default_folders: list[str]
    headline: str

    @cached_property
    def search_text(self) -> list[str]:
        terms = []
        for course_plan, action in self.rows:
            course = course_plan.course
            name = course.name or course.target
            file = action.file
            remote = f"{file.folder_path}/{file.name}".lstrip("/") if file else ""
            local = rel(action.dest, course_plan.course_dir) if action.dest else ""
            terms.append(f"{name} {remote} {local}".casefold())
        return terms

    @classmethod
    def build(cls, plan: SyncPlan, cfg: Config) -> _Preview:
        errors: list[tuple[CoursePlan, Action]] = []
        defaulted: list[tuple[CoursePlan, Action]] = []
        others: list[tuple[CoursePlan, Action]] = []
        skipped_rows: list[tuple[CoursePlan, Action]] = []
        courses: set[str] = set()
        all_courses: set[str] = set()
        default_folders: set[str] = set()
        programs = 0
        for course_plan in plan.plans:
            course = course_plan.course
            for action in course_plan.actions:
                row = (course_plan, action)
                all_courses.add(course.id)
                if action.kind is Kind.SKIP:
                    skipped_rows.append(row)
                    continue
                courses.add(course.id)
                if action.file is not None and is_program(action.file.name):
                    programs += 1
                if action.kind is Kind.ERROR:
                    errors.append(row)
                elif is_default_routed(action):
                    defaulted.append(row)
                    default_folders.add(cfg.course_default_target(course))
                else:
                    others.append(row)
        return cls(
            rows=[*errors, *defaulted, *others, *skipped_rows],
            visible_rows=len(errors) + len(defaulted) + len(others),
            course_count=len(courses),
            course_count_with_skipped=len(all_courses),
            skipped=skipped_reasons(plan),
            problems=len(errors),
            programs=programs,
            default_count=len(defaulted),
            default_folders=sorted(default_folders),
            headline=plan_summary_short(plan),
        )


class SyncView(View):
    """Preview table; with ``auto`` it asks to sync right away (home: "s")."""

    TITLE = "Sync"
    BINDINGS: ClassVar = [
        # The footer shows what fits in 80 columns; the rest is in ? and the status lines.
        Binding("escape,q", "back", "Back"),
        Binding("s", "start", "Sync now", show=False),
        Binding("d", "details", "Details", show=False),
        Binding("slash", "filter", "Filter", show=False),
        Binding("plus", "add_rule", "Rule"),
        Binding("b", "report", "Sorted wrong?"),
        Binding("f", "open_folder", "Open folder", show=False),
        Binding("v", "toggle_skipped", "Show skipped", show=False),
        Binding("i", "ignore", "Never download", show=False),
        Binding("w", "history", "Open files", show=False),
        Binding("c", "courses", "Courses", show=False),
        Binding("enter", "enter_action", "Details", show=False),
        Binding("right_square_bracket", "page(1)", "Next page", show=False),
        Binding("left_square_bracket", "page(-1)", "Previous page", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
        Binding("r", "refresh", show=False),  # before 0.4.2; r is Rules on the home screen
        Binding("j", "cursor('down')", show=False),
        Binding("k", "cursor('up')", show=False),
    ]

    def __init__(self, auto: bool = False) -> None:
        super().__init__()
        self.auto = auto
        self._generation = 0
        self.row_actions: list[Action] = []
        self.plan: SyncPlan | None = None
        self._preview: _Preview | None = None
        self._plan_cfg: Config | None = None
        self.page = 0
        self.page_size = 500
        self.show_skipped = False
        self.running = False
        self.cancel = False
        self.used = False  # the plan was executed (or tried): it is stale now
        self.date_changes: list[Change] = []

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        yield Static("Fetching course data from Stud.IP…", id="status", classes="status")
        with ActionBar(classes="action-bar"):
            yield Button("Sync now (s)", variant="primary", id="btn-sync")
            yield Button("Open files (w)", id="btn-history", disabled=True)
            yield Button("Sort files", id="btn-sort", disabled=True)
            yield Button("Details (d)", id="btn-details")
            yield Button("Filter (/)", id="btn-filter")
            yield Button("Open folder (f)", id="btn-folder")
            yield Button("Refresh", id="btn-refresh")
            yield Button("Show skipped (v)", id="btn-skipped")
            yield Button("Never download (i)", id="btn-ignore")
            yield Button("Create rule (+)", id="btn-rule")
            yield Button("Report sorting (b)", id="btn-report")
            yield Button("Courses (c)", id="btn-courses")
            yield Button("Previous page", id="btn-prev")
            yield Button("Next page", id="btn-next")
        yield Input(
            placeholder="Filter course, source or target · Enter returns · Esc clears",
            id="plan-filter",
        )
        yield DataTable(id="plan", cursor_type="row", zebra_stripes=True)
        with Horizontal(classes="action-bar", id="stop-bar"):
            yield Button("Stop after this file (Esc)", id="btn-stop")
        yield ProgressBar(id="progress", show_eta=False, show_percentage=False)
        yield RichLog(id="log", markup=True, wrap=True)
        yield Footer()

    ROW_ACTIONS = frozenset({"details", "add_rule", "report", "ignore"})

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Row actions only where there is a row: never on an empty or running screen."""
        if action == "history":
            return self.used and not self.running
        if action in self.ROW_ACTIONS:
            return self.plan is not None and bool(self.row_actions)
        if action == "start":
            return not self.running and (self.used or bool(self._todo()))
        if action == "filter":
            return bool(self.row_actions) or bool(
                self.plan and self.query_one("#plan-filter", Input).value
            )
        if action in ("page", "toggle_skipped"):
            return self.plan is not None
        if action in ("refresh", "courses"):
            return not self.running
        return True

    @on(Button.Pressed, "#btn-history")
    def action_history(self) -> None:
        self.app.open_action("w")  # type: ignore[attr-defined]

    @on(Button.Pressed, "#btn-sort")
    def sort_files(self) -> None:
        self.app.open_action("r")  # type: ignore[attr-defined]

    def action_courses(self) -> None:
        self.app.open_action("c")  # type: ignore[attr-defined]

    def _columns(self, with_course: bool) -> None:
        table = self.query_one(DataTable)
        self._with_course = with_course
        self._width = self.size.width
        self._compact = self._width < (106 if with_course else 90)
        table.clear(columns=True)
        if self._compact:
            table.add_columns("Plan", "File / destination · reason")
        else:
            names = ["Plan", "Course"] if with_course else ["Plan"]
            table.add_columns(*names, "File", "→ Saved as", "Why")

    def on_resize(self) -> None:
        if self.plan and self.size.width != self._width:
            table = self.query_one(DataTable)
            cursor = table.cursor_row
            self.show_plan(self.plan)
            table.move_cursor(row=cursor)

    def on_mount(self) -> None:
        self._columns(True)
        self.query_one("#progress", ProgressBar).display = False
        self.query_one(RichLog).display = False
        self.query_one("#plan-filter", Input).display = False
        self.query_one(DataTable).focus()
        self.action_refresh()

    def on_screen_resume(self) -> None:
        """Reload preview if config changed while away (e.g. Settings or Courses)."""
        if not self.running and self._plan_cfg is not None and self.app.cfg is not self._plan_cfg:  # type: ignore[attr-defined]
            self.action_refresh()

    @on(Button.Pressed, "#btn-sync")
    def _btn_sync(self) -> None:
        self.action_start()

    @on(Button.Pressed, "#btn-details")
    def _btn_details(self) -> None:
        self.action_details()

    @on(Button.Pressed, "#btn-filter")
    def _btn_filter(self) -> None:
        self.action_filter()

    @on(Button.Pressed, "#btn-folder")
    def _btn_folder(self) -> None:
        self.action_open_folder()

    @on(Button.Pressed, "#btn-refresh")
    def _btn_refresh(self) -> None:
        self.action_refresh()

    @on(
        Button.Pressed,
        "#btn-skipped, #btn-ignore, #btn-rule, #btn-report, #btn-courses, #btn-prev, #btn-next",
    )
    def _more(self, event: Button.Pressed) -> None:
        commands = {
            "btn-skipped": self.action_toggle_skipped,
            "btn-ignore": self.action_ignore,
            "btn-rule": self.action_add_rule,
            "btn-report": self.action_report,
            "btn-courses": self.action_courses,
            "btn-prev": lambda: self.action_page(-1),
            "btn-next": lambda: self.action_page(1),
        }
        commands[event.button.id or ""]()

    @on(DataTable.RowHighlighted)
    def _sync_buttons(self) -> None:
        has_rows = bool(self.row_actions)
        btn_sync = self.query_one("#btn-sync", Button)
        for button in self.query("#btn-history, #btn-sort"):
            button.disabled = not self.used or self.running
        btn_sync.label = "Reload preview" if self.used else "Sync now (s)"
        btn_sync.disabled = self.running or (
            not self.used and (self.plan is None or not self._todo())
        )
        self.query_one("#btn-details", Button).disabled = self.running or not has_rows
        self.query_one("#btn-filter", Button).disabled = self.running or (
            not has_rows and not self.query_one("#plan-filter", Input).value
        )
        self.query_one("#btn-refresh", Button).disabled = self.running or self.used
        skip = self.query_one("#btn-skipped", Button)
        skip.disabled = self._preview is None or not self._preview.skipped
        skip.label = "Hide skipped (v)" if self.show_skipped else "Show skipped (v)"
        self.query_one("#btn-prev", Button).disabled = not self.plan or self.page == 0
        self.query_one("#btn-next", Button).disabled = not self.plan or (
            self.page + 1
        ) * self.page_size >= getattr(self, "_matched_rows", 0)
        index = self.query_one(DataTable).cursor_row
        row = self.row_actions[index] if 0 <= index < len(self.row_actions) else None
        for button in self.query("#btn-ignore, #btn-rule, #btn-report"):
            button.disabled = not row or not row.file
        self.query_one("#btn-ignore", Button).label = (
            "Resume sync (i)"
            if row and row.reason == SkipReason.IGNORED.value
            else "Never download (i)"
        )
        self.query_one(".action-bar").display = not self.running
        self.query_one(Footer).display = not self.running
        self.query_one("#stop-bar").display = self.running
        self.query_one("#btn-stop").display = self.running
        if self.plan and self.query_one("#plan-filter", Input).value.strip():
            btn_sync.label = f"Sync all {self._todo()} (s)"
            btn_sync.disabled = not has_rows or not self._todo()

    def action_open_folder(self) -> None:
        target = self.cfg.root
        rows = self.row_actions
        table = self.query_one(DataTable)
        if not self.running and rows and 0 <= table.cursor_row < len(rows):
            action = rows[table.cursor_row]
            if action.dest is not None and action.dest.parent.exists():
                target = action.dest.parent
            elif (course := self.cfg.courses.get(action.course_id)) is not None:
                cdir = self.cfg.course_dir(course)
                if cdir.exists():
                    target = cdir
        if problem := open_path(target):
            self.notify(esc(problem), severity="error")

    @work(thread=True, exclusive=True)
    def load_plan(self, generation: int, cfg: Config) -> None:
        def current(fn, *args) -> None:
            # Even a cancelled thread can finish an in-flight HTTP request.
            if generation == self._generation and self.cfg is cfg:
                fn(*args)

        def progress(done: int, total: int, title: str) -> None:
            self._call(
                current,
                self._busy,
                done,
                total,
                f"Reading course [b]{done + 1}/{total}[/b]: {esc(clip(title, 50))}…",
            )

        try:  # two retries (3 s): offline shows quickly, a hiccup is still survived
            with self.client(max_retries=2) as client, State(paths.state_db()) as state:
                plan = build_plan(client, cfg, state, on_course=progress)
                complete = (  # every configured course listed all its files
                    not plan.errors
                    and not plan.closed
                    and not plan.missing
                    and not any(
                        a.kind is Kind.ERROR and a.file is None
                        for p in plan.plans
                        for a in p.actions
                    )
                )
                if (
                    complete and generation == self._generation and self.cfg is cfg
                ):  # only then: failures of files Stud.IP no longer lists go
                    state.forget_failures_except(
                        {a.file.id for p in plan.plans for a in p.actions if a.file}
                    )
        except (ApiError, AuthError, StateError) as exc:
            self._call(current, self.handle_worker_error, exc)
            return
        finally:
            self._call(current, self._idle)
        self._call(current, self.show_plan, plan, cfg)

    def show_plan(self, plan: SyncPlan, cfg: Config | None = None) -> None:
        if self.running:
            return
        first = self.plan is None
        if self.plan is not plan or self._preview is None:
            self._preview = _Preview.build(plan, cfg or self.cfg)
        preview = self._preview
        self.plan = plan
        if cfg is not None:
            self._plan_cfg = cfg
        self.used = False
        # Back from a finished or stopped run: the table again, not the old log.
        self.query_one("#progress", ProgressBar).display = False
        self.query_one(RichLog).display = False
        table = self.query_one(DataTable)
        # One course in the table: the course column only repeats it.
        course_count = (
            preview.course_count_with_skipped if self.show_skipped else preview.course_count
        )
        self._columns(course_count > 1)
        self.row_actions = []

        query = self.query_one("#plan-filter", Input).value.casefold().strip()
        rows = preview.rows
        total = len(rows) if self.show_skipped else preview.visible_rows
        matched = total
        if query:
            rows = [
                row
                for row, terms in islice(zip(preview.rows, preview.search_text, strict=True), total)
                if query in terms
            ]
            matched = len(rows)
        last_page = max(0, (matched - 1) // self.page_size)
        self.page = max(0, min(self.page, last_page))
        start = self.page * self.page_size
        for course_plan, a in rows[start : min(start + self.page_size, matched)]:
            course = course_plan.course
            short = Path(course.target).name or course.name or course.target
            local = rel(a.dest, course_plan.course_dir) if a.dest else ""
            note, note_style = why(a)
            if (
                a.kind is Kind.SKIP
                and a.file is not None
                and a.reason in EXCLUSIONS
                and (detail := exclusion_detail(a.file, self.cfg.course_exclude(course)))
            ):
                note = f"{a.reason}: {detail}"
            flagged = is_default_routed(a)
            row_style = "bold" if flagged else ("dim" if a.kind is Kind.SKIP else "")
            self.row_actions.append(a)
            filename = a.file.name if a.file else Path(local).name
            folder = str(Path(local).parent) if local else ""
            if folder == ".":
                folder = "course root"
            target = local if local and Path(local).name != filename else folder
            cells = [Text(planned_label(a), style=row_style)]
            if self._compact:
                width = max(10, self._width - 16)
                prefix = clip(short, 12) + " · " if self._with_course else ""
                line = prefix + file_label(filename, max(8, width - len(prefix)))
                second = f"→ {target} · {note}" if target and note else target or note
                cells.append(Text(line + "\n" + clip(second, width), style=row_style))
                table.add_row(*cells, height=2)
            else:
                if self._with_course:
                    cells.append(Text(clip(short, 14), style=course_color(course_plan.course.id)))
                room = self._width - (36 if self._with_course else 20)
                cells += [
                    Text(file_label(filename, room * 2 // 5), style=row_style),
                    Text(clip(target, room * 3 // 10), style=row_style),
                    Text(clip(note, room * 3 // 10), style=note_style),
                ]
                table.add_row(*cells)
        self._matched_rows = matched
        table.display = bool(self.row_actions)
        if first and self.row_actions:
            table.focus()
        self.refresh_bindings()
        self._sync_buttons()
        todo = self._todo()
        lines = course_warnings(plan)
        if len(plan.plans) == 1:
            course = plan.plans[0].course
            sem = clip(course.name or course.target, 32)
            if plan.unavailable:
                sem += " · " + course_status(plan)
        else:
            sem = course_status(plan)
        if preview.problems:
            lines.append(f"! {plural(preview.problems, 'problem')} · see details")
        if preview.default_folders:
            n = preview.default_count
            lines.append(
                f"[yellow]! [b]{esc(n)}[/b] {'file goes' if n == 1 else 'files go'} to "
                f"[b]{esc(', '.join(preview.default_folders))}[/b][/yellow] [dim]- no match[/dim]"
            )
        skipped = preview.skipped
        if skipped:
            detail = ", ".join(f"{n} {r}" for r, n in skipped.items())
            toggle = "v hides them" if self.show_skipped else "v shows them"
            lines.append(
                f"[dim]◎ {esc(sum(skipped.values()))} not downloaded ({esc(detail)}) - "
                f"{toggle}[/dim]"
            )
        if preview.programs:
            lines.append(
                f"[dim]⚙ {plural(preview.programs, 'program file')} (.exe, scripts …) "
                "- downloaded, never opened from here[/dim]"
            )
        if plan.unconfigured:
            lines.append(
                f"{plural(len(plan.unconfigured), 'new course')} not set up yet "
                "[dim]- c sets them up[/dim]"
            )
        if query:
            lines.insert(
                0,
                f"{matched} of {total} shown · Sync applies to all {todo}"
                if matched
                else "No matches · Esc clears filter",
            )
        if matched > self.page_size:
            lines.append(
                f"[dim]Rows {start + 1}-{min(start + self.page_size, matched)} of {matched} "
                "· brackets change page · / filters[/dim]"
            )
        extra = "".join(f"\n{line}" for line in lines)
        if todo:
            self.status(f"{preview.headline} · {esc(sem)}{extra}")
        elif plan.unavailable or plan.planning_errors:
            self.status(f"[b]Incomplete preview[/b] · {esc(sem)}{extra}")
        elif not plan.plans:
            self.status(f"No active courses · c opens Courses{extra}")
        else:
            headline = (
                "No pending downloads."
                if skipped or plan.unconfigured
                else "✓ Everything is up to date."
            )
            self.status(f"{headline} {esc(sem)}{extra}")
        if self.auto:
            self.auto = False
            if todo:
                self.action_start()

    def action_page(self, step: int) -> None:
        if self.plan is None or self.running:
            return
        last = max(0, (getattr(self, "_matched_rows", 0) - 1) // self.page_size)
        self.page = max(0, min(last, self.page + step))
        self.show_plan(self.plan)

    def action_filter(self) -> None:
        if not self.check_action("filter", ()):
            return
        field = self.query_one("#plan-filter", Input)
        field.display = True
        field.focus()

    @on(Input.Submitted, "#plan-filter")
    def filter_submitted(self) -> None:
        if self.row_actions:
            self.query_one(DataTable).focus()

    @on(Input.Changed, "#plan-filter")
    def filter_changed(self) -> None:
        self.page = 0
        if self.plan is not None and not self.running:
            self.show_plan(self.plan)

    def action_details(self) -> None:
        rows = self.row_actions
        index = self.query_one(DataTable).cursor_row
        if self.running or index >= len(rows):
            return
        action = rows[index]
        file = action.file
        course = self.cfg.courses.get(action.course_id)
        reason = self._explain(action)
        body = f"Target: {action.dest or ''}\nWhy: {reason}"
        if file:
            label = (course.name or course.target) if course else action.course_id
            body = (
                f"Course: {label}\nSource: {file.folder_path}/{file.name}\n"
                f"Size: {size_text(file.size)}\nMIME: {file.mime_type}\n"
                f"Changed: {file.chdate.astimezone():%d.%m.%Y %H:%M}\n"
                f"Description: {file.description or '-'}\n" + body
            )
        self.app.push_screen(DetailScreen(body))

    def _explain(self, action: Action) -> str:
        """Why the file goes where it goes, as a sentence (the details dialog)."""
        course = self.cfg.courses.get(action.course_id)
        file = action.file
        if action.kind is Kind.SKIP and file is not None and course is not None:
            detail = exclusion_detail(file, self.cfg.course_exclude(course))
            return f"not downloaded: {action.reason}" + (f" ({detail})" if detail else "")
        if is_default_routed(action) and file is not None and course is not None:
            folder = file.folder_path.strip("/").split("/")[-1] if file.folder_path else ""
            where = f'the Stud.IP folder "{folder}"' if folder else "the course's top folder"
            return (
                f"no rule of yours matched, and neither {where} nor the file name says what "
                f"the file is (slides, exercises, exams …) - so it goes to the default folder "
                f"{self.cfg.course_default_target(course)}. + adds a rule, b reports it."
            )
        text, _ = why(action)
        return text or action.reason or "-"

    def _todo(self) -> int:
        if self._preview is None:
            return 0
        return self._preview.visible_rows - self._preview.problems

    def action_enter_action(self) -> None:
        if self.running:
            return
        if self.used:
            self.action_start()
        elif self.row_actions:
            self.action_details()

    @on(DataTable.RowSelected)
    def _row_selected(self) -> None:
        self.action_enter_action()

    def action_ignore(self) -> None:
        """Never download the selected file (or download it again, if ignored)."""
        table = self.query_one(DataTable)
        rows = self.row_actions
        if self.running or not rows or table.cursor_row >= len(rows):
            return
        action = rows[table.cursor_row]
        if action.file is None:
            return
        try:
            with State(paths.state_db()) as state:
                if action.file.id in state.ignored_ids():
                    state.unignore(action.file.id)
                    self.notify(f"{esc(action.file.name)} will be synced again.")
                else:
                    state.ignore(action.file.id, action.course_id, action.file.name)
                    state.clear_failure(action.file.id)
                    self.notify(f"{esc(action.file.name)} will never be downloaded.")
        except StateError as exc:
            self.notify(esc(exc), severity="error")
            return
        self.action_refresh()

    def action_report(self) -> None:
        """Write a report about a wrongly sorted file, to check and send yourself."""
        table = self.query_one(DataTable)
        rows = self.row_actions
        if self.running or not rows or table.cursor_row >= len(rows):
            return
        action = rows[table.cursor_row]
        if action.file is None:
            return
        route = action.route
        if route and route.rule_id and not route.rule_id.startswith("auto:"):
            # A report helps the keyword lists; a rule of your own is yours to change.
            self.notify(
                f"Placed by your own rule {esc(route.rule_id)}: nothing to report. "
                "Go back (Esc) and open Rules (r) to view or remove it.",
                severity="warning",
            )
            return
        title, body = report_text(action.file.folder_path, action.file.name, action.route)
        self.app.push_screen(ReportScreen(title, body))

    def action_add_rule(self) -> None:
        """A rule for files like the selected one: by its Stud.IP folder or its name."""
        table = self.query_one(DataTable)
        rows = self.row_actions
        if self.running or not rows or table.cursor_row >= len(rows):
            return
        action = rows[table.cursor_row]
        course = self.cfg.courses.get(action.course_id)
        if action.file is None or course is None:
            return
        route = action.route
        if (
            route
            and route.rule_id
            and not route.rule_id.startswith("auto:")
            and not route.by_default
        ):
            self.notify(
                f"Already placed by your rule {esc(route.rule_id)}; "
                "go back (Esc) and open Rules (r) to change or remove it.",
                severity="warning",
            )
            return
        choose_rule(self, course, action.file, self.action_refresh)

    def action_toggle_skipped(self) -> None:
        if self.plan is None:
            return
        self.show_skipped = not self.show_skipped
        self.page = 0
        self.show_plan(self.plan)

    def after_login(self) -> None:
        self.action_refresh()

    def _discard_plan(self) -> None:
        self._generation += 1
        self.plan = None
        self._preview = None
        self.row_actions.clear()
        self.page = 0
        table = self.query_one(DataTable)
        table.clear()
        table.display = False
        field = self.query_one("#plan-filter", Input)
        field.display = False
        field.value = ""
        self.refresh_bindings()
        self._sync_buttons()

    def action_refresh(self) -> None:
        if self.running:
            return
        self.used = False
        self.query_one(".view-title", Static).update(" [b]Sync preview[/b]")
        self._plan_cfg = self.cfg
        self._discard_plan()
        self.query_one(RichLog).display = False
        self.busy(text="Fetching course data from Stud.IP…")
        self.load_plan(self._generation, self.cfg)

    @on(Button.Pressed, "#btn-stop")
    def stop_run(self) -> None:
        if self.running:
            self.action_back()

    def action_back(self) -> None:
        field = self.query_one("#plan-filter", Input)
        if field.has_focus:
            if field.value:
                field.value = ""
            field.display = False
            self.query_one(DataTable).focus()
            return
        if field.value and not self.running:
            field.value = ""
            field.display = False
            return
        if self.running:
            self.cancel = True
            self.query_one("#btn-stop").disabled = True
            self.status("[yellow]Stopping after the current file…[/yellow]")
        else:
            self.app.pop_screen()

    def action_start(self) -> None:
        if self.running:
            return
        if self.used:
            self.action_refresh()
            return
        plan, cfg = self.plan, self.cfg
        if not plan or not self._todo() or self._plan_cfg is not cfg:
            return
        if self.query_one("#plan-filter", Input).value.strip() and not self.row_actions:
            return
        total = self._todo()

        def confirmed(ok: bool | None) -> None:
            if self.plan is not plan or self.cfg is not cfg:
                return
            if ok is None:  # review the complete plan, including rows hidden by a filter
                self.query_one("#plan-filter", Input).value = ""
                self.query_one("#plan-filter", Input).display = False
                self.page = 0
                self.show_plan(plan)
                self.query_one(DataTable).focus()
            elif ok:
                self.running = self.used = True
                self.cancel = False
                self.date_changes = []
                self._discard_plan()
                self._prepare_run(total)
                self.run_sync(plan, cfg)

        detail = plan_summary(plan, width=min(70, self.size.width - 10))
        question = f"Sync all {plural(total, 'change')}?"
        if plan.unavailable:
            question += f"  ! {plan.unavailable} unavailable"
        if plan.planning_errors:
            question += f"  ! {plural(plan.planning_errors, 'problem')}"
        self.app.push_screen(
            ConfirmScreen(question, detail, review=f"Review {total} (p)"),
            confirmed,
        )

    @work(thread=True, exclusive=True)
    def run_sync(self, plan: SyncPlan, cfg: Config) -> None:
        def started(action: Action) -> None:
            if self.cancel:
                raise KeyboardInterrupt
            name = action.file.name if action.file else self._action_label(action)
            self._call(
                self.status, f"Syncing {esc(file_label(name, 48))} · Esc stops after this file"
            )

        def progress(action: Action) -> None:
            self._call(self._log_action, action)
            if self.cancel:
                raise KeyboardInterrupt

        def failed(action: Action, message: str) -> None:
            self._call(self._log_failed, action, message)
            if self.cancel:  # Esc works even when every file fails (network down)
                raise KeyboardInterrupt

        try:
            with self.client() as client, State(paths.state_db()) as state:
                result = execute_plan(
                    plan,
                    cfg,
                    state,
                    client,
                    on_start=started,
                    on_progress=progress,
                    on_failed=failed,
                    on_course=lambda p: self._call(self._log_course, p),
                )
                if cfg.watch_dates:
                    courses = [(p.course.id, p.course.name or p.course.target) for p in plan.plans]
                    self._call(self.status, "Checking course dates…")
                    self.date_changes = check_dates(client, state, courses)
        except KeyboardInterrupt:
            self._call(
                self.status,
                "[yellow]Stopped.[/yellow] Finished files are recorded; "
                "the rest follows with the next sync.",
            )
            self._call(self.app.refresh_home, remote_changed=True)  # type: ignore[attr-defined]
            return
        except Locked:
            self._call(
                self.status,
                "[yellow]Another sync is running right now (auto-sync?).[/yellow] "
                "Try again in a moment.",
            )
            return
        except (ApiError, AuthError, StateError) as exc:
            self.handle_worker_error(exc)
            return
        except OSError as exc:
            self._call(self.status, f"[red]{esc(self.short_paths(str(exc)))}[/red]")
            return
        else:
            self._call(self._finish_run, result, plan)
        finally:
            self._call(self._after_run_cleanup)

    def _after_run_cleanup(self) -> None:
        self.running = False
        self.query_one(".view-title", Static).update(
            " [b]Sync result[/b] · Enter reloads · Esc returns"
        )
        self.query_one("#progress", ProgressBar).display = False
        self.refresh_bindings()
        self._sync_buttons()

    def _prepare_run(self, total: int) -> None:
        self.query_one(".view-title", Static).update(" [b]Sync in progress[/b]")
        self.query_one("#btn-stop").disabled = False
        self.query_one(DataTable).display = False
        self.refresh_bindings()
        self._sync_buttons()
        bar = self.query_one("#progress", ProgressBar)
        bar.display = True
        bar.update(total=total, progress=0)
        log = self.query_one(RichLog)
        log.clear()
        log.display = True
        log.focus()
        self.status(
            f"Syncing {plural(total, 'change')}…  [dim]Esc stops after the current file[/dim]"
        )

    def _action_label(self, action: Action) -> str:
        if action.dest is None:
            return action.file.name if action.file else ""
        course = self.cfg.courses.get(action.course_id)
        if course is not None:
            return rel(action.dest, self.cfg.course_dir(course))
        return rel(action.dest, self.cfg.root)

    def _log_course(self, p: CoursePlan) -> None:
        self.query_one(RichLog).write(f"[b]{esc(p.course.name or p.course.target)}[/b]")

    def _log_action(self, action: Action) -> None:
        self.query_one("#progress", ProgressBar).advance(1)
        name = self._action_label(action)
        if action.kind is Kind.REFRESH:
            self.query_one(RichLog).write(f"· {esc(name)} · unchanged content")
            return
        self.query_one(RichLog).write(
            f"[{STYLE[action.kind]}]{SYMBOL[action.kind]}[/] {esc(name)}"
            + ("" if action.kind is Kind.DOWNLOAD else f"  [dim]{action.kind.value}[/]")
        )

    def _log_failed(self, action: Action, message: str) -> None:
        self.query_one("#progress", ProgressBar).advance(1)
        name = self._action_label(action)
        self.query_one(RichLog).write(
            f"[red]✗[/] {esc(name)}  [dim]{esc(clip(self.short_paths(message), 80))}[/]"
        )

    def _finish_run(self, result, plan: SyncPlan) -> None:
        log = self.query_one(RichLog)
        new = sum(1 for a in result.outcome.done if a.transfers)
        log.write("")
        failed_count = len(result.outcome.failed)
        log.write(
            f"[b]Done.[/b] [b]{esc(new)}[/b] downloaded"
            + (f", [red][b]{esc(failed_count)}[/b] failed[/red]" if failed_count else "")
            + (
                f", {plural(len(result.outcome.extracted), 'archive')} extracted"
                if result.outcome.extracted
                else ""
            )
            + "."
        )
        for action, msg in result.outcome.failed:
            name = action.file.name if action.file else ""
            log.write(f"[red]✗ {esc(name)}: {esc(self.short_paths(msg))}[/red]")
        failed_ids = {id(a) for a, _ in result.outcome.failed}
        for p in plan.plans:
            for a in p.actions:
                if a.kind is Kind.ERROR:
                    log.write(f"! {esc(p.course.name or p.course.target)} · {esc(a.reason)}")
        for warning in course_warnings(plan):
            log.write(warning)
        for course_plan in plan.plans:
            label = course_plan.course.name or course_plan.course.target
            default_folder = self.cfg.course_default_target(course_plan.course)
            defaulted = [
                a for a in course_plan.actions if is_default_routed(a) and id(a) not in failed_ids
            ]
            if defaulted:
                log.write(
                    f"[yellow]! [b {course_color(course_plan.course.id)}]{esc(clip(label, 30))}"
                    f"[/]: [b]{len(defaulted)}[/b] in "
                    f"[b]{esc(default_folder)}[/b][/yellow] [dim]{esc(_names(defaulted))}[/dim]"
                )
            by_reason: dict[str, list[Action]] = {}
            for a in course_plan.actions:
                if a.kind is Kind.SKIP:
                    by_reason.setdefault(a.reason or "skipped", []).append(a)
            for reason, actions in by_reason.items():
                log.write(
                    f"[dim]◎ {esc(clip(label, 30))}: {len(actions)} not downloaded, "
                    f"{esc(reason)}: {esc(_names(actions))}[/dim]"
                )
        for m in result.merges:
            if m.written:
                log.write(f"✓ Merged slides · {esc(m.output)}")
            elif m.reason.startswith("failed:"):
                log.write(f"! {esc(m.course)} · {esc(m.reason)}")
        for line in unlocked_lines(result.outcome):
            log.write(line)
        for change in self.date_changes:
            log.write(f"[yellow]● date[/yellow] {esc(change.text())}")
        try:
            with State(paths.state_db()) as state:
                to_move = len(pending_moves(self.cfg, state))
        except StateError:
            to_move = 0
        if to_move:
            log.write(reorganize_hint(to_move))
        problems = failed_count + plan.planning_errors + result.merge_errors
        title = "! Partial sync" if problems or plan.unavailable else "✓ Sync finished"
        summary = f"[b]{title}[/b] · {new} downloaded · {course_status(plan)}"
        if plan.unavailable:
            summary += f" · {plan.unavailable} unavailable"
        if problems:
            summary += f" · {plural(problems, 'problem')}"
        self.status(summary)
        self.app.refresh_home(remote_changed=True)  # type: ignore[attr-defined]
