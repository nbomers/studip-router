"""RulesView screens."""

from __future__ import annotations

import math
import mimetypes
from datetime import date, datetime
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    SelectionList,
    Static,
    TabbedContent,
    TabPane,
)

from .. import auth, paths
from ..api import ApiError, AuthFailed
from ..auth import AuthError
from ..config import ConfigError
from ..config_edit import remove_rule
from ..models import RemoteFile
from ..planner import build_router, exclusion_detail, exclusion_reason
from ..rename import RenameError
from ..reorganize import remote_from_record
from ..report import esc
from ..rules import match_values
from ..state import FileRecord, State, StateError
from ..suggest import (
    Suggestion,
    suggest_rules,
)
from ..tomlwrite import append_blocks, rule_block
from .common import View, backup_name, clip, file_label, plural, rel
from .file_rule import choose_rule
from .widgets import (
    ActionBar,
    ConfirmScreen,
    DetailScreen,
    course_color,
)


class RulesView(View):
    TITLE = "Rules"
    HINT = "Sort local files and test routing"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("p", "defaults", "Default folders"),
        Binding("o", "reorganize", "Reorganize", show=False),
        Binding("plus", "new_rule", "New rule", show=False),
        Binding("t", "example", "Test", show=False),
        Binding("w", "write", "Add selected suggestions", show=False),
        Binding("x", "delete_rule", "Delete rule", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.stored: list[FileRecord] = []
        self.suggestions: list[tuple[str, Suggestion]] = []
        self.skipped: list[tuple[str, str]] = []  # (course, why) not looked at
        self.defaulted: dict[tuple[str, str], int] = {}
        self._rule_rows: list[tuple[str, str, str]] = []  # (course_id, course_label, rule_id)

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with TabbedContent(id="rule-tabs"):
            with TabPane("Suggestions", id="tab-suggest"):
                yield Static("Looking at your Stud.IP folders…", id="status", classes="status")
                with ActionBar(classes="action-bar"):
                    yield Button("Add selected rules (w)", variant="primary", id="btn-write")
                    yield Button("Refresh", id="btn-refresh")
                yield SelectionList[int](id="suggestions")
            with TabPane("Default folders", id="tab-default"):
                yield Static(id="stored-status", classes="status")
                with ActionBar(classes="action-bar"):
                    yield Button("Create rule (+)", variant="primary", id="new-rule")
                    yield Button("Review moves (o)", id="reorganize")
                yield DataTable(id="default-files", cursor_type="row", zebra_stripes=True)
            with TabPane("Test", id="tab-test"), VerticalScroll(classes="form"):
                yield Label("Course (part of the name or folder)")
                yield Input(id="test-course", placeholder="e.g. networks")
                yield Label("File name on Stud.IP")
                yield Input(id="test-name", placeholder="e.g. Blatt 3.pdf")
                yield Label("Stud.IP folder (optional)")
                yield Input(id="test-folder", placeholder="e.g. Übungsblätter")
                yield Static(
                    "[dim]Type a course and a file name to see where it would go.[/dim]",
                    id="test-result",
                    classes="status",
                )
                yield Static("[dim]Optional metadata for testing rules & exclusions:[/dim]")
                yield Label("Size in MB")
                yield Input(value="1", id="test-size")
                yield Label("MIME type  [dim](empty: from the file name)[/dim]")
                yield Input(id="test-mime", placeholder="e.g. application/pdf")
                yield Label("Changed  [dim](date, e.g. 2026-10-01; empty: today)[/dim]")
                yield Input(id="test-date", placeholder=date.today().isoformat())
                yield Label("Description")
                yield Input(id="test-description")
                yield Label("Stud.IP folder type (optional)")
                yield Input(id="test-folder-type")
                yield Label("Stud.IP file ID (optional)")
                yield Input(id="test-file-id")
            with TabPane("Your rules", id="tab-list"):
                with ActionBar(classes="action-bar"):
                    yield Button("Details (Enter)", id="rule-details", variant="primary")
                    yield Button("Test (t)", id="rule-example")
                    yield Button("Delete (x)", id="btn-delete-rule")
                yield DataTable(id="rules-table", cursor_type="row", zebra_stripes=True)
                with VerticalScroll(id="rule-list-scroll"):
                    yield Static(id="rule-list")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#btn-write", Button).disabled = True
        self.query_one("#default-files", DataTable).add_columns("Course", "File", "Folder")
        self.render_rule_list()
        self._load_stored()
        if self.stored:
            self.action_defaults()
        if auth.has_password(self.cfg.base_url, self.cfg.username):
            self.load()
        else:
            self.status("Log in to fetch suggestions. Saved files are available offline.")

    def on_resize(self) -> None:
        if getattr(self, "_width", self.size.width) != self.size.width:
            self.render_rule_list()
            self._load_stored()

    def on_screen_resume(self) -> None:
        if self.query("#default-files") and self.query_one("#default-files", DataTable).columns:
            self._load_stored()
            self.render_rule_list()

    def _load_stored(self) -> None:
        table = self.query_one("#default-files", DataTable)
        cursor = table.cursor_row
        table.clear()
        active = {c.id: c for c in self.cfg.courses.values() if not c.exclude}
        self.stored = []
        try:
            with State(paths.state_db()) as state:
                self.stored = [r for r in state.default_routed() if r.course_id in active]
        except StateError as exc:
            self.notify(esc(exc), severity="error")
        width = max(10, (self.size.width - 9) // 3)
        for r in self.stored:
            c = active[r.course_id]
            actual = Path(r.local_path)
            table.add_row(
                Text(clip(c.name or c.target, width)),
                Text(file_label(actual.name, width)),
                Text(clip(rel(actual.parent, self.cfg.course_dir(c)), width)),
            )
        if self.stored:
            table.move_cursor(row=min(cursor, len(self.stored) - 1))
        table.display = bool(self.stored)
        self.query_one("#new-rule", Button).disabled = not self.stored
        self.status(
            f"{plural(len(self.stored), 'saved file')} in default folders · moving is separate"
            if self.stored
            else "No saved files in default folders for active courses.",
            "stored-status",
        )

    def action_defaults(self) -> None:
        self.query_one(TabbedContent).active = "tab-default"
        if self.stored:
            self.call_after_refresh(self.query_one("#default-files").focus)

    @on(Button.Pressed, "#reorganize")
    def action_reorganize(self) -> None:
        self.app.open_action("o")  # type: ignore[attr-defined]

    @on(DataTable.RowSelected, "#default-files")
    @on(Button.Pressed, "#new-rule")
    def action_new_rule(self) -> None:
        index = self.query_one("#default-files", DataTable).cursor_row
        if not 0 <= index < len(self.stored):
            return
        record = self.stored[index]
        choose_rule(
            self,
            self.cfg.courses[record.course_id],
            remote_from_record(record),
            self._rule_added,
            stored=True,
        )

    def _rule_added(self) -> None:
        self.render_rule_list()
        self._load_stored()
        self.status("Rule saved. Review moves (o) to apply it to local files.", "stored-status")
        if auth.has_password(self.cfg.base_url, self.cfg.username):
            self.action_refresh()

    def _selected_rule(self):
        index = self.query_one("#rules-table", DataTable).cursor_row
        if 0 <= index < len(self._rule_rows):
            cid, _, rid = self._rule_rows[index]
            return self.cfg.courses[cid], next(
                r for r in self.cfg.courses[cid].rules if r.id == rid
            )
        return None

    @on(DataTable.RowSelected, "#rules-table")
    @on(Button.Pressed, "#rule-details")
    def rule_details(self) -> None:
        if selected := self._selected_rule():
            c, r = selected
            conditions = [f"{k} = {v}" for k, v in match_values(r.match).items()] or ["All files"]
            lines = [
                c.name or c.target,
                r.id,
                *conditions,
                "Skip" if r.skip else f"Target: {r.target}",
                f"Rename: {r.rename or 'unchanged'}",
                f"Unzip: {r.unzip if r.unzip is not None else 'inherit'}",
            ]
            self.app.push_screen(DetailScreen("\n".join(lines)))

    @on(Button.Pressed, "#rule-example")
    def action_example(self) -> None:
        if selected := self._selected_rule():
            c, r = selected
            try:
                with State(paths.state_db()) as state:
                    files = (remote_from_record(rec) for rec in state.for_course(c.id).values())
                    sample = next((f for f in files if r.match.test(f)[0]), None)
            except StateError as exc:
                self.notify(esc(exc), severity="error")
                return
            values = {
                "course": c.name or c.target,
                "name": sample.name if sample else "Example.pdf",
                "folder": sample.folder_path if sample else (r.match.folder or "").replace("*", ""),
                "file-id": sample.id if sample else r.match.file_id or "",
                "size": str(sample.size / 1024**2) if sample else "1",
                "mime": sample.mime_type if sample else "",
                "date": sample.chdate.isoformat() if sample else date.today().isoformat(),
                "description": sample.description if sample else "",
                "folder-type": sample.folder_type if sample else "",
            }
            for key, value in values.items():
                self.query_one("#test-" + key, Input).value = value
            self.query_one(TabbedContent).active = "tab-test"
            self.call_after_refresh(self.query_one("#test-name").focus)
            self.test_changed()

    @on(TabbedContent.TabActivated, "#rule-tabs")
    def _tab_changed(self) -> None:
        self.refresh_bindings()

    @on(Button.Pressed, "#btn-write")
    def _btn_write(self) -> None:
        self.action_write()

    @on(Button.Pressed, "#btn-refresh")
    def _btn_refresh(self) -> None:
        self.action_refresh()

    @on(Button.Pressed, "#btn-delete-rule")
    def _btn_delete_rule(self) -> None:
        self.action_delete_rule()

    def after_login(self) -> None:
        self.action_refresh()

    def action_refresh(self) -> None:
        self.status("Looking at your Stud.IP folders…")
        self.load()

    def render_rule_list(self) -> None:
        table = self.query_one("#rules-table", DataTable)
        cursor = table.cursor_row
        self._width = self.size.width
        narrow = self._width < 95
        table.clear(columns=True)
        if narrow:
            table.add_columns("Course / rule", "Target / conditions")
        else:
            table.add_columns("Course", "Rule", "Matches", "→ Target")
        self._rule_rows = []
        lines: list[str] = []
        for c in self.cfg.courses.values():
            if c.exclude:
                continue
            label = c.name or c.target
            for r in c.rules:
                what = (
                    " · ".join(f"{key}={value}" for key, value in match_values(r.match).items())
                    or "everything"
                )
                target = "skip" if r.skip else (r.target or "")
                if r.rename:
                    target = f"{target}  (rename {r.rename})"
                if narrow:
                    left = max(10, self._width // 3)
                    right = max(14, self._width - left - 7)
                    table.add_row(
                        Text(clip(label, left) + "\n" + clip(r.id, left), style=course_color(c.id)),
                        Text(clip(target, right) + "\n" + clip(what, right)),
                        height=2,
                    )
                else:
                    room = self._width - 11
                    table.add_row(
                        Text(clip(label, room // 5), style=course_color(c.id)),
                        Text(clip(r.id, room // 5), style="bold"),
                        Text(clip(what, room // 3)),
                        Text(clip(target, room // 4), style="dim" if r.skip else ""),
                    )
                self._rule_rows.append((c.id, label, r.id))
            if not c.rules:
                default_target = esc(self.cfg.course_default_target(c))
                lines.append(
                    f"[b {course_color(c.id)}]{esc(clip(label, 40))}[/]  "
                    f"[dim]no custom rules · otherwise → {default_target}[/dim]"
                )
        if self._rule_rows:
            table.move_cursor(row=min(cursor, len(self._rule_rows) - 1))
        table.display = bool(self._rule_rows)
        for button in self.query("#btn-delete-rule, #rule-details, #rule-example"):
            button.disabled = not self._rule_rows
        if not self._rule_rows:
            lines.insert(
                0,
                "[dim]No custom rules yet — automatic sorting handles your folders.[/dim]",
            )
        lines.append(
            "[dim]You can also edit all rules directly in Settings (,) → Edit file (e).[/dim]"
        )
        self.query_one("#rule-list", Static).update("\n".join(lines))
        self.refresh_bindings()

    def action_delete_rule(self) -> None:
        if self.query_one("#rule-tabs", TabbedContent).active != "tab-list":
            return
        table = self.query_one("#rules-table", DataTable)
        if not self._rule_rows or table.cursor_row >= len(self._rule_rows):
            return
        course_id, course_label, rule_id = self._rule_rows[table.cursor_row]

        def confirmed(ok: bool | None) -> None:
            if not ok:
                return
            try:
                self.app.cfg = remove_rule(self.cfg.path, course_id, rule_id)  # type: ignore[attr-defined]
            except (ConfigError, OSError, KeyError) as exc:
                self.notify(f"Could not remove rule: {esc(exc)}", severity="error")
                return
            self.app.invalidate_status()  # type: ignore[attr-defined]
            self.notify(f"Removed rule [b]{esc(rule_id)}[/b] from {esc(course_label)}.")
            self.render_rule_list()
            self.test_changed()

        self.app.push_screen(
            ConfirmScreen(
                f"Delete rule “{esc(rule_id)}” from {esc(course_label)}?",
                f"Files already synced stay where they are. A backup is kept as "
                f"{esc(backup_name(self.cfg))}.",
                default=False,
            ),
            confirmed,
        )

    @work(thread=True, exclusive=True)
    def load(self) -> None:
        cfg = self.cfg
        found: list[tuple[str, Suggestion]] = []
        skipped: list[tuple[str, str]] = []
        defaulted: dict[tuple[str, str], int] = {}
        try:
            with self.client() as client:
                active = [c for c in cfg.courses.values() if not c.exclude]
                for c in self.counted(active, lambda c: c.name or c.target):
                    known = {r.match.folder for r in c.rules if r.match.folder}
                    try:
                        files = client.files(c.id)
                    except AuthFailed:
                        raise
                    except ApiError as exc:  # one course must not hide the others
                        skipped.append(
                            (
                                c.name or c.target,
                                "files closed to you" if exc.no_access else str(exc),
                            )
                        )
                        continue
                    for s in suggest_rules(
                        files,
                        cfg.course_dir(c),
                        {r.id for r in c.rules},
                        by_name=not cfg.auto_route,
                        own=cfg.keywords,
                        auto=cfg.auto_route,
                    ):
                        if s.rule["match"].get("folder") not in known:
                            found.append((c.id, s))
                    # where a rule would really help: folders whose files fall through
                    route = build_router(cfg, c)
                    for f in files:
                        try:
                            if route(f).by_default:
                                top = f.folder_path.strip("/").split("/")[0] or "(top folder)"
                                key = (c.name or c.target, top)
                                defaulted[key] = defaulted.get(key, 0) + 1
                        except RenameError:
                            continue
        except (ApiError, AuthError) as exc:
            self.handle_worker_error(exc)
            return
        finally:
            self.idle()
        self._call(self.fill, found, skipped, defaulted)

    def fill(
        self,
        found: list[tuple[str, Suggestion]],
        skipped: list[tuple[str, str]] | None = None,
        defaulted: dict[tuple[str, str], int] | None = None,
    ) -> None:
        self.suggestions = found
        if skipped is not None:
            self.skipped = skipped
        if defaulted is not None:
            self.defaulted = defaulted
        names = {c.id: c.name or c.target for c in self.cfg.courses.values()}
        selection = self.query_one(SelectionList)
        selection.clear_options()
        for i, (cid, s) in enumerate(found):
            match = s.rule["match"]
            what = (
                f"folder “{match['folder'].strip('*')}”"
                if match.get("folder")
                else f"file names like {s.category}"
            )
            selection.add_option(
                (
                    f"[b {course_color(cid)}]{esc(clip(names[cid], 28))}[/]: "
                    f"{esc(clip(what, 40))} → "
                    f"[b]{esc(s.rule['target'])}[/b]  [dim]({s.files} "
                    f"file{'s' if s.files != 1 else ''})[/dim]",
                    i,
                    True,
                )
            )
        text = (
            f"{plural(len(found), 'suggestion')} - [b]w[/b] adds the ticked ones "
            "[dim](Space ticks)[/dim]"
            if found
            else "[b]✓ No new suggestions[/b] [dim]- automatic sorting and your rules "
            "cover the folders it can recognise[/dim]"
        )
        for (course, folder), count in sorted(self.defaulted.items(), key=lambda kv: -kv[1])[:5]:
            text += (
                f"\n[yellow]! {esc(clip(course, 28))}: {plural(count, 'file')} in "
                f"“{esc(clip(folder, 30))}” → default folder[/yellow] "
                "[dim]· p for saved files, + in Preview for pending files[/dim]"
            )
        if self.skipped:
            skipped_names = ", ".join(clip(name, 30) for name, _ in self.skipped)
            reasons = {why for _, why in self.skipped}
            reason = reasons.pop() if len(reasons) == 1 else "details in the log"
            text += f"\n[dim]◎ not looked at: {esc(skipped_names)} ({esc(reason)})[/dim]"
        self.status(text)
        selection.display = bool(found)  # no empty box under "No new suggestions"
        self.query_one("#btn-write", Button).disabled = not found
        self.refresh_bindings()
        if found and self.query_one("#rule-tabs", TabbedContent).active == "tab-suggest":
            selection.focus()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        tabs = self.query_one("#rule-tabs", TabbedContent)
        if action == "write":
            return bool(self.suggestions) and tabs.active == "tab-suggest"
        if action == "new_rule":
            return tabs.active == "tab-default" and bool(self.stored)
        if action in ("delete_rule", "example"):
            return bool(self._rule_rows) and tabs.active == "tab-list"
        return True

    def action_write(self) -> None:
        if self.query_one("#rule-tabs", TabbedContent).active != "tab-suggest":
            return
        chosen = self.query_one(SelectionList).selected
        if not chosen:
            return

        def write(ok: bool | None) -> None:
            if not ok:
                return
            blocks = [
                rule_block(cid, s.rule, s.reason)
                for i, (cid, s) in enumerate(self.suggestions)
                if i in chosen
            ]
            try:
                append_blocks(self.cfg.path, blocks, "rules added in the TUI")
                self.app.reload_config()  # type: ignore[attr-defined]
            except Exception as exc:
                self.notify(f"Could not write: {esc(exc)}", severity="error")
                return
            if self.app.cfg is None:  # type: ignore[attr-defined]
                self.notify(
                    f"Config invalid after writing: {esc(self.app.config_error)}",  # type: ignore[attr-defined]
                    severity="error",
                )
                self.app.go_home()  # type: ignore[attr-defined]
                return
            self.app.invalidate_status()  # type: ignore[attr-defined]
            self.notify(f"Added {plural(len(blocks), 'rule')}.")
            self.render_rule_list()
            self.fill([], [], {})
            self.load()

        self.app.push_screen(
            ConfirmScreen(f"Add {plural(len(chosen), 'rule')} to your config?"), write
        )

    @on(Input.Changed)
    def test_changed(self) -> None:
        query = self.query_one("#test-course", Input).value.strip().casefold()
        name = self.query_one("#test-name", Input).value.strip()
        folder = self.query_one("#test-folder", Input).value.strip()
        result = self.query_one("#test-result", Static)
        if not query or not name:
            result.update("[dim]Type a course and a file name to see where it would go.[/dim]")
            return
        hits = [
            c
            for c in self.cfg.courses.values()
            if not c.exclude and (query in c.name.casefold() or query in c.target.casefold())
        ]
        if len(hits) != 1:
            result.update(
                f"[yellow]{esc(len(hits))} courses match - type more of the name.[/yellow]"
                if hits
                else "[yellow]No active course matches.[/yellow]"
            )
            return
        course = hits[0]
        try:
            size_mb = float(self.query_one("#test-size", Input).value.replace(",", ".") or 0)
            if not math.isfinite(size_mb) or size_mb < 0 or size_mb > 1e9:
                raise ValueError("Size must be between 0 and 1,000,000,000 MB")
            typed = self.query_one("#test-date", Input).value.strip()
            changed = datetime.fromisoformat(typed) if typed else datetime.now()
            if changed.tzinfo is None:
                changed = changed.astimezone()
        except ValueError as exc:
            result.update(f"[yellow]Invalid simulation metadata: {esc(exc)}[/yellow]")
            return
        file = RemoteFile(
            id=self.query_one("#test-file-id", Input).value or "test",
            course_id=course.id,
            name=name,
            folder_path=folder,
            size=int(size_mb * 1024 * 1024),
            chdate=changed,
            mime_type=self.query_one("#test-mime", Input).value.strip()
            or mimetypes.guess_type(name)[0]
            or "application/octet-stream",
            description=self.query_one("#test-description", Input).value,
            folder_type=self.query_one("#test-folder-type", Input).value,
            downloadable=True,
        )
        exclude = self.cfg.course_exclude(course)
        if excluded := exclusion_reason(file, exclude):
            detail = exclusion_detail(file, exclude)
            extra = f" ({detail})" if detail else ""
            result.update(f"[yellow]Not downloaded: {esc(excluded.value)}{esc(extra)}[/yellow]")
            return
        try:
            route = build_router(self.cfg, course)(file)
        except RenameError as exc:
            result.update(f"[red]{esc(exc)}[/red]")
            return
        if route.skip:
            result.update(f"Rule [b]{esc(route.rule_id)}[/b]: not downloaded (skip)")
            return
        where = f"{esc(course.target)}/[b]{esc(route.subdir)}[/b]/{esc(route.name)}"
        if route.by_default:
            reason = "[yellow]nothing matched - default folder[/yellow]"
        elif route.rule_id and route.rule_id.startswith("auto:"):
            reason = f"by {esc(route.why or 'folder name')}"
        else:
            reason = f"your rule [b]{esc(route.rule_id)}[/b]"
        result.update(f"→ {where}\n[dim]{reason}[/dim]")
