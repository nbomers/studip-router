"""RulesView screens."""

from __future__ import annotations

import math
import mimetypes
from datetime import date, datetime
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
    Label,
    SelectionList,
    Static,
    TabbedContent,
    TabPane,
)

from ..api import ApiError, AuthFailed
from ..auth import AuthError
from ..config import ConfigError
from ..config_edit import remove_rule
from ..models import RemoteFile
from ..planner import build_router, exclusion_detail, exclusion_reason
from ..rename import RenameError
from ..report import esc
from ..rules import match_values
from ..suggest import (
    Suggestion,
    suggest_rules,
)
from ..tomlwrite import append_blocks, rule_block
from .common import View, backup_name, clip, plural
from .widgets import (
    ConfirmScreen,
    course_color,
)


class RulesView(View):
    TITLE = "Rules"
    HINT = "w add suggestions · x delete rule · Ctrl+R refresh"
    BINDINGS: ClassVar = [
        *View.BINDINGS,
        Binding("w", "write", "Add selected suggestions"),
        Binding("x", "delete_rule", "Delete rule"),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.suggestions: list[tuple[str, Suggestion]] = []
        self.skipped: list[tuple[str, str]] = []  # (course, why) not looked at
        self.defaulted: dict[tuple[str, str], int] = {}
        self._rule_rows: list[tuple[str, str, str]] = []  # (course_id, course_label, rule_id)

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with TabbedContent(id="rule-tabs"):
            with TabPane("Suggestions", id="tab-suggest"):
                yield Static("Looking at your Stud.IP folders…", id="status", classes="status")
                with Horizontal(classes="action-bar"):
                    yield Button("Add selected rules (w)", variant="primary", id="btn-write")
                    yield Button("Refresh", id="btn-refresh")
                yield SelectionList[int](id="suggestions")
            with TabPane("Test a file name", id="tab-test"), VerticalScroll(classes="form"):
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
            with TabPane("Your rules", id="tab-list"):
                with Horizontal(classes="action-bar"):
                    yield Button("Delete selected rule (x)", variant="error", id="btn-delete-rule")
                yield DataTable(id="rules-table", cursor_type="row", zebra_stripes=True)
                with VerticalScroll(id="rule-list-scroll"):
                    yield Static(id="rule-list")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#rules-table", DataTable).add_columns(
            "Course", "Rule", "Matches", "→ Target"
        )
        self.query_one("#btn-write", Button).disabled = True
        self.render_rule_list()
        self.load()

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
        table.clear()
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
                table.add_row(
                    Text(clip(label, 28), style=course_color(c.id)),
                    Text(clip(r.id, 24), style="bold"),
                    Text(clip(what, 36)),
                    Text(clip(target, 32), style="dim" if r.skip else ""),
                )
                self._rule_rows.append((c.id, label, r.id))
            if not c.rules:
                default_target = esc(self.cfg.course_default_target(c))
                lines.append(
                    f"[b {course_color(c.id)}]{esc(clip(label, 40))}[/]  "
                    f"[dim]no custom rules · otherwise → {default_target}[/dim]"
                )
        table.display = bool(self._rule_rows)
        self.query_one("#btn-delete-rule", Button).disabled = not self._rule_rows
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
            else "[green]✓ No new suggestions[/green] [dim]- automatic sorting and your rules "
            "cover the folders it can recognise[/dim]"
        )
        for (course, folder), count in sorted(self.defaulted.items(), key=lambda kv: -kv[1])[:5]:
            text += (
                f"\n[yellow]! {esc(clip(course, 28))}: {esc(count)} file(s) in "
                f"“{esc(clip(folder, 30))}” go to the default folder[/yellow] "
                "[dim]- Preview (p), then + on a file adds a rule for them[/dim]"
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
        if action == "delete_rule":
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
            self.notify(f"Added {len(blocks)} rule(s).")
            self.render_rule_list()
            self.fill([], [], {})
            self.load()

        self.app.push_screen(ConfirmScreen(f"Add {len(chosen)} rule(s) to your config?"), write)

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
            id="test",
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
