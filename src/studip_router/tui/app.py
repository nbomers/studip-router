"""The Textual app and its home screen."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Footer, OptionList, Static
from textual.widgets.option_list import Option

from .. import __version__, auth, new_version, paths, update_hold
from ..api import ApiError, AuthFailed, StudipClient
from ..config import Config, ConfigError, load
from ..config_edit import open_in_editor
from ..news import fetch_news, unread
from ..reorganize import pending_moves
from ..report import esc
from ..semester import detect as detect_semester_change
from ..state import State, StateError
from ..sync import CourseStatus, list_courses, resolve_semester
from .common import open_path
from .settings import THEMES, SettingsScreen
from .setup import SetupScreen
from .views import (
    CoursesView,
    DatesView,
    DoctorView,
    HistoryView,
    MergeView,
    NewsView,
    ReorganizeView,
    RulesView,
    SemesterView,
    SyncView,
)
from .widgets import (
    HelpScreen,
    PasswordScreen,
    load_course_groups,
    save_course_groups,
    set_course_order,
    use_light_colors,
)

LOGO = "[b]studip[/b][dim]·[/dim]router"

# key, title, description, factory. The first PRIMARY ones are always on the home
# screen; the rest sit behind "More" (their keys work everywhere anyway).
ACTIONS: list[tuple[str, str, str, Callable[[], Screen]]] = [
    ("s", "Sync now", "get new files", lambda: SyncView(True)),
    ("w", "What's new", "latest files", HistoryView),
    ("a", "Announcements", "course news", NewsView),
    ("t", "Dates", "changes, exams", DatesView),
    ("c", "Courses", "what to sync", CoursesView),
    ("p", "Preview", "where files would go", SyncView),
    ("r", "Rules", "sort files your way", RulesView),
    ("o", "Reorganize", "move to new folders", ReorganizeView),
    ("n", "New semester", "new folders, archive old courses", SemesterView),
    ("m", "Merge slides", "all slides in one PDF", MergeView),
    ("comma", "Settings", "options, account", SettingsScreen),
    ("d", "Doctor", "check the setup", DoctorView),
]
PRIMARY = {"s", "w", "a", "t", "c"}
NEEDS_LOGIN = {"s", "p", "a", "c", "r", "t", "n"}
KEY_LABEL = {"comma": ","}


def _summary(summary: dict) -> str:
    parts = []
    for key, label in (("new", "new"), ("failed", "failed"), ("course_errors", "course errors")):
        if summary.get(key):
            parts.append(f"{summary[key]} {label}")
    if summary.get("interrupted"):
        parts.append("interrupted")
    return " · ".join(parts) or ("nothing new" if summary else "")


def _ago(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    minutes = int((datetime.now(UTC) - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{esc(minutes)} min ago"
    if minutes < 48 * 60:
        return f"{esc(minutes // 60)} h ago"
    return then.astimezone().strftime("%d.%m.%Y")


def _to_ui(app: App, callback: Callable[..., object], *args: object, **kwargs: object) -> None:
    """Run ``callback`` on the UI thread from a plain thread, unless the app has quit.

    ``call_from_thread`` on a closed app creates a coroutine that is never awaited
    (a RuntimeWarning); the status thread is a daemon that may outlive the app.
    """
    loop = getattr(app, "_loop", None)
    if not app.is_running or loop is None or loop.is_closed():
        return
    with contextlib.suppress(RuntimeError):  # closed between the check and the call
        app.call_from_thread(callback, *args, **kwargs)


class HomeScreen(Screen):
    """One suggested next step, five everyday actions, the rest behind "More"."""

    BINDINGS: ClassVar = [
        *[
            Binding(key, f"run('{key}')", title, show=key == "comma")
            for key, title, _, _ in ACTIONS
        ],
        Binding("f", "open_folder", "Open folder"),
        Binding("plus", "toggle_more", "More"),
        Binding("j", "move(1)", show=False),
        Binding("k", "move(-1)", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("e", "edit_config", "Edit config", show=False),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.more = False
        self._next: tuple[str, str] = ("", "")

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(LOGO, id="logo")
            yield Static(id="who")
        yield Static(id="next", classes="card")
        yield Static(id="facts")
        yield OptionList(id="actions")
        yield Footer()

    @staticmethod
    def _option(key: str, title: str, description: str, dim: bool = False) -> Option:
        text = Text(no_wrap=True, overflow="ellipsis")  # narrow terminals: cut, never wrap
        text.append(f" {KEY_LABEL.get(key, key):>2}  ", style="bold dim" if dim else "bold")
        text.append(f"{title:<15} ", style="dim" if dim else "")
        text.append(description, style="dim")
        return Option(text, id=key)

    def _fill_actions(self, next_key: str = "", next_label: str = "") -> None:
        self._next = (next_key, next_label)
        actions = self.query_one("#actions", OptionList)
        highlighted = actions.highlighted
        # Keep the cursor on the same action, not the same row: when the status
        # arrives and the list changes, Enter must still do what was shown.
        previous_id = (  # row 0 is the suggestion: the default, not a choice to keep
            actions.get_option_at_index(highlighted).id
            if highlighted and highlighted < actions.option_count
            else None
        )
        actions.clear_options()
        if next_key:
            text = Text(no_wrap=True, overflow="ellipsis")
            text.append(" ↵  ", style="bold")
            text.append(next_label, style="bold")
            actions.add_option(Option(text, id=f"next:{next_key}"))
            actions.add_option(None)
        actions.add_options([self._option(*a[:3]) for a in ACTIONS if a[0] in PRIMARY])
        if self.more:
            actions.add_option(None)
            actions.add_options(
                [self._option(*a[:3], dim=True) for a in ACTIONS if a[0] not in PRIMARY]
            )
            actions.add_option(Option(Text("  +  Fewer", style="dim"), id="more"))
        else:
            hidden = "preview, rules, merge, settings …"
            text = Text(no_wrap=True, overflow="ellipsis")
            text.append("  +  ", style="bold")
            text.append(f"{'More':<15} ")
            text.append(hidden, style="dim")
            actions.add_option(Option(text, id="more"))
        ids = [actions.get_option_at_index(i).id for i in range(actions.option_count)]
        if previous_id is not None and not previous_id.startswith("next:") and previous_id in ids:
            actions.highlighted = ids.index(previous_id)
        else:
            actions.highlighted = 0  # the suggested step, also when it changed

    def on_mount(self) -> None:
        self._fill_actions()
        self.query_one(OptionList).focus()
        self.refresh_status()

    def on_screen_resume(self) -> None:
        self.refresh_status()

    COMPACT_HEIGHT = 21  # below: the card goes, the actions (which repeat it) stay; 80x24 keeps it

    def on_resize(self) -> None:
        compact = self.size.height < self.COMPACT_HEIGHT
        self.query_one("#next").display = not compact
        self.query_one("#top").styles.height = 2 if compact else 3

    def refresh_status(self) -> None:
        app: StudipRouterApp = self.app  # type: ignore[assignment]
        cfg = app.cfg
        self.query_one("#next", Static).border_title = "next step"
        if cfg is None:
            self.query_one("#who", Static).update(f"[red]config problem[/red]  v{__version__}")
            self.query_one("#next", Static).update(
                f"[red]The config file has a problem.[/red]\n[dim]{esc(app.config_error[:200])}"
                "[/dim]"
            )
            self.query_one("#facts", Static).update("")
            self._fill_actions("e", "Open the config file")
            return
        logged_in = auth.has_password(cfg.base_url, cfg.username)
        profile = f" · profile {esc(paths.profile())}" if paths.profile() else ""
        self.query_one("#who", Static).update(
            f"{esc(cfg.username)} @ {esc(cfg.base_url.split('//')[-1])}{profile}"
            f"  [dim]v{__version__}[/dim]"
        )
        state_error = ""
        last = None
        tracked = default_routed = failed = 0
        try:
            with State(paths.state_db()) as state:
                last = state.last_run()
                tracked, default_routed = state.file_counts()
                failed = state.pending_failures()
        except StateError as exc:
            state_error = str(exc)
        to_move = getattr(self, "_move_count", 0)
        last_summary: dict = {}
        if last and last["summary"]:
            with contextlib.suppress(ValueError):
                last_summary = json.loads(last["summary"])
        active = sum(1 for c in cfg.courses.values() if not c.exclude)
        if not to_move:  # the moves of the update are done: later ones are your rules'
            app.updated_from = None
        self._local = {
            "never": last is None,
            "when": _ago(last["finished_at"] if last else None),
            "last": _summary(last_summary),
            "tracked": tracked,
            "courses": active,
            "default_routed": default_routed,
            "default_folder": cfg.default_target,
            "to_move": to_move,
            "failed": failed,
            "course_errors": int(last_summary.get("course_errors", 0) or 0),
            "paused": paths.auth_pause_file().exists(),
            "logged_in": logged_in,
            "state_error": state_error,
        }
        cached = app.status_cache() if logged_in else None
        self._show_status(cached)
        if not state_error:
            self.load_move_count(cfg)
        if logged_in and cached is None and not self._local["paused"]:
            self.load_remote_status()

    def load_move_count(self, cfg: Config) -> None:
        if getattr(self, "_moves_fetching", False):
            return
        self._moves_fetching = True
        state_path = paths.state_db()

        def calculate() -> None:
            try:
                with State(state_path) as state:
                    count = len(pending_moves(cfg, state))
                previous = update_hold.seen_version()
                update_hold.mark_seen()
                _to_ui(self.app, self._got_move_count, cfg, count, previous)
            except Exception:
                pass  # a status hint must not prevent starting or quitting
            finally:
                self._moves_fetching = False

        threading.Thread(target=calculate, daemon=True).start()

    def _got_move_count(self, cfg: Config, count: int, previous: str | None) -> None:
        if self.app.cfg is not cfg or not self.is_mounted:  # type: ignore[attr-defined]
            return
        if count and previous != __version__:
            self.app.updated_from = previous or "an older version"  # type: ignore[attr-defined]
        self._move_count = count
        self._local["to_move"] = count
        cached = (
            self.app.status_cache()  # type: ignore[attr-defined]
            if self._local.get("logged_in")
            else None
        )
        self._show_status(cached)

    def _steps(self, remote: dict | None) -> list[tuple[str, str, str]]:
        """What needs doing, most important first: (message, key, action label)."""
        local = self._local
        steps: list[tuple[str, str, str]] = []
        if local.get("state_error"):
            steps.append((f"[red]{esc(local['state_error'])}[/red]", "d", "Run Doctor"))
        if local["paused"]:
            steps.append(
                (
                    "[red]Auto-sync is paused: Stud.IP rejected the password.[/red]",
                    "login",
                    "Log in again",
                )
            )
        elif not local["logged_in"]:
            steps.append(("Log in to Stud.IP to get started.", "login", "Log in"))
        if local["course_errors"]:
            steps.append(
                (
                    f"[red]{local['course_errors']} course(s) could not be read last time.[/red]",
                    "p",
                    "See what is wrong",
                )
            )
        if local["failed"]:
            steps.append(
                (f"[red][b]{local['failed']}[/b] file(s) failed last time.[/red]", "s", "Try again")
            )
        change = remote.get("semester") if remote else None
        if change:
            if change["new"]:
                message = (
                    f"[yellow]New semester [b]{esc(change['title'])}[/b]: "
                    f"{change['new']} new course{'s' if change['new'] != 1 else ''}, "
                    f"{change['old']} from before.[/yellow]"
                )
                label = "Set up the new semester"
            else:
                message = (
                    f"[yellow]{change['old']} course{'s have' if change['old'] != 1 else ' has'}"
                    " ended.[/yellow]"
                )
                label = "Archive " + ("them" if change["old"] != 1 else "it")
            steps.append((message, "n", label))
        elif remote and remote.get("new_courses"):
            n = remote["new_courses"]
            steps.append(
                (
                    f"[yellow]{n} new course{'s' if n != 1 else ''} on Stud.IP.[/yellow]",
                    "c",
                    "Choose whether to sync " + ("them" if n != 1 else "it"),
                )
            )
        if local["never"] and local["logged_in"]:
            steps.append(("[b]Ready[/b] for the first sync.", "s", "Start the first sync"))
        if local["to_move"]:
            updated = self.app.updated_from  # type: ignore[attr-defined]
            steps.append(
                (
                    f"[yellow]{local['to_move']} synced file(s) belong in another folder now"
                    + (f" (new in {__version__}, before: {esc(updated)})" if updated else "")
                    + ".[/yellow]",
                    "o",
                    "Move them",
                )
            )
        if local["default_routed"]:
            steps.append(
                (
                    f"[yellow]{local['default_routed']} file(s) landed in "
                    f"{esc(local['default_folder'])}.[/yellow]",
                    "r",
                    "Sort them with rules",
                )
            )
        if remote and remote.get("unread"):
            steps.append((f"[b]{remote['unread']}[/b] unread announcement(s).", "a", "Read them"))
        return steps

    def _show_status(self, remote: dict | None) -> None:
        if self.app.cfg is None or not self.is_mounted:  # type: ignore[attr-defined]
            return
        local = self._local
        steps = self._steps(remote)
        if steps:
            message, key, label = steps[0]
            rest = [m for m, _, _ in steps[1:3]]
        else:
            message, key, label = (
                f"[green]✓ [b]All good.[/b][/green] Last sync [b]{esc(local['when'])}[/b].",
                "s",
                "Sync now",
            )
            rest = []
        body = message  # the action itself is the highlighted line below
        if rest:
            body += "\n[dim]then: " + " · ".join(rest) + "[/dim]"
        self.query_one("#next", Static).update(body)
        self._fill_actions(key, label)

        facts = [f"last sync [b]{esc(local['when'])}[/b]"]
        if local["last"]:
            facts[0] += f" [dim]({esc(local['last'])})[/dim]"
        facts.append(
            f"[b]{local['tracked']}[/b] files in [b]{local['courses']}[/b] "
            f"course{'s' if local['courses'] != 1 else ''}"
        )
        if remote is not None and remote.get("offline"):
            facts.append("[yellow]Stud.IP not reachable[/yellow] [dim](tried again in 1 min)[/dim]")
        elif remote is not None and "unread" in remote:
            facts.append(f"[b]{esc(remote['unread'])}[/b] unread")
        if remote is not None and remote.get("newer"):
            facts.append(
                f"[cyan]{esc(remote['newer'])} available[/cyan] [dim](update studip-router)[/dim]"
            )
        self.query_one("#facts", Static).update("  ·  ".join(facts))

    def load_remote_status(self) -> None:
        # A daemon thread instead of a worker: quitting must never wait for a slow
        # or unreachable server just to fill the status cards.
        app: StudipRouterApp = self.app  # type: ignore[assignment]
        if app.status_fetching:  # one fetch at a time (mount and resume both ask)
            return
        app.status_fetching = True
        threading.Thread(target=self._remote_status, daemon=True).start()

    def _remote_status(self) -> None:
        app: StudipRouterApp = self.app  # type: ignore[assignment]
        generation = app.status_generation
        try:
            self._fetch_remote_status(app, generation)
        finally:
            app.status_fetching = False
        if app.status_generation != generation:  # changed meanwhile (news read, sync)
            app.invalidate_status()
            _to_ui(app, self.refresh_status)

    def _fetch_remote_status(self, app: StudipRouterApp, generation: int) -> None:
        cfg = app.cfg
        if cfg is None:
            return
        try:
            # status cards: one try, short timeout - offline must show within seconds
            with (
                app.make_client(max_retries=0, timeout=10) as client,
                State(paths.state_db()) as state,
            ):
                sem = resolve_semester(client, cfg.semester)
                entries, _ = list_courses(client, cfg, sem)
                # Colours before the announcements: one course whose announcements
                # fail must not cost them (Stud.IP is reachable, the list just came).
                with contextlib.suppress(Exception):
                    save_course_groups(client.course_groups(client.me()["id"]))
                change = None
                with contextlib.suppress(Exception):  # best effort, like the colours
                    change = detect_semester_change(client, cfg)
                items = [
                    n
                    for c in cfg.courses.values()
                    if not c.exclude
                    for n in fetch_news(client, c.id, c.name or c.target)
                ]
                fresh = unread(state, items)
            newer = None
            if cfg.update_check:  # opt-in, best effort, at most once a week
                newer = new_version.check()
        except AuthFailed:
            # Never misreport a wrong password as "offline": pause auto-sync and show login step.
            with contextlib.suppress(OSError):
                pause = paths.auth_pause_file()
                pause.parent.mkdir(parents=True, exist_ok=True)
                pause.write_text("login failed\n")
            if app.status_generation == generation:
                _to_ui(app, self.refresh_status)
            return
        except Exception:  # status cards are best effort, never crash the app
            if app.status_generation != generation:
                return
            offline: dict = {"offline": True}
            app.set_status_cache(offline)
            _to_ui(app, self._show_status, offline)
            return
        if app.status_generation != generation:
            return
        remote = {
            "newer": newer,
            "unread": len(fresh),
            "new_courses": sum(1 for e in entries if e.status is CourseStatus.UNCONFIGURED),
            "semester": {
                "title": change.semester.title,
                "new": len(change.new_courses),
                "old": len(change.old_courses),
            }
            if change
            else None,
        }
        app.set_status_cache(remote)
        _to_ui(app, self._show_status, remote)

    def action_move(self, step: int) -> None:
        actions = self.query_one(OptionList)
        if step > 0:
            actions.action_cursor_down()
        else:
            actions.action_cursor_up()

    @on(OptionList.OptionSelected, "#actions")
    def selected(self, event: OptionList.OptionSelected) -> None:
        option_id = event.option.id or ""
        if option_id == "more":
            self.action_toggle_more()
            return
        self.action_run(option_id.removeprefix("next:"))

    def action_toggle_more(self) -> None:
        self.more = not self.more
        self._fill_actions(*self._next)

    def action_open_folder(self) -> None:
        cfg = self.app.cfg  # type: ignore[attr-defined]
        if cfg is None:
            self.notify("The config has a problem - press e to open it.", severity="error")
            return
        if problem := open_path(cfg.root):
            self.notify(esc(problem), severity="warning")

    def action_run(self, key: str) -> None:
        if key == "login":
            self.app.ask_password(self.refresh_status)  # type: ignore[attr-defined]
        elif key == "e":
            self.action_edit_config()
        else:
            self.app.open_action(key)  # type: ignore[attr-defined]

    def action_help(self) -> None:
        self.app.push_screen(HelpScreen())

    def action_edit_config(self) -> None:
        with self.app.suspend():
            problem = open_in_editor(paths.config_file())
        if problem:
            self.notify(esc(problem), severity="error")
        self.app.reload_config()  # type: ignore[attr-defined]
        self.app.invalidate_status()  # type: ignore[attr-defined]
        self.refresh_status()


class StudipRouterApp(App):
    """The terminal UI.

    Crash tracebacks are printed without local variables: they could contain the
    Stud.IP or a PDF password (Textual shows locals by default).
    """

    TITLE = "studip-router"
    CSS = """
    Screen { background: $background; }
    #top { height: 3; padding: 1 2 0 2; }
    #logo { width: 1fr; color: $accent; }
    #who { width: auto; color: $text-muted; }
    #next { height: auto; min-height: 3; border: round $accent; padding: 0 1; margin: 1 2 0 2;
            border-title-color: $accent; border-title-style: bold; }
    #facts { height: auto; padding: 0 3; margin-top: 1; color: $text-muted; }
    #actions { height: 1fr; margin: 1 2; border: round $accent 50%; padding: 0 1; }
    #actions:focus { border: round $accent; }
    .view-title {
        background: $accent 20%;
        color: $text;
        padding: 0 1;
        height: auto;
        min-height: 1;
    }
    .status { padding: 1 2; height: auto; }
    .action-bar { height: auto; padding: 0 2 1 2; }
    .action-bar Button { height: 1; border: none; padding: 0 2; margin-right: 1; min-width: 8; }
    .section { padding: 1 0 0 0; height: auto; }
    .section-title { color: $accent; text-style: bold; padding: 1 2 0 2; height: auto; }
    DataTable { height: 1fr; }
    #progress, #busy { padding: 0 2; height: 1; width: 100%; }
    #progress Bar, #busy Bar { width: 1fr; }
    #log, #merge-log, #doctor-log, #dates-log { height: 1fr; border: round $panel; padding: 0 1; }
    #news-list { width: 45%; }
    #news-body { padding: 1 2; border: round $panel; }
    .form { padding: 1 2; height: auto; }
    .form Label { margin-top: 1; }
    .form Input { width: 100%; max-width: 80; }
    ConfirmScreen, PasswordScreen, ChoiceScreen, TextScreen, HelpScreen,
    ReportScreen, DetailScreen {
        align: center middle;
    }
    .report { width: 90; max-width: 100%; }
    #report-body { height: 12; }
    .dialog { width: 82; max-width: 100%; overflow-y: auto; height: auto;
              max-height: 90%; padding: 1 2; border: thick $accent;
              background: $surface; }
    .dialog OptionList { height: auto; max-height: 20; }
    #help-scroll, #detail-scroll { height: auto; max-height: 24; }
    #confirm-scroll { height: auto; max-height: 16; margin-bottom: 1; }
    .help { width: 76; max-width: 100%; }
    .news-narrow #news-list { width: 100%; }
    .news-narrow #news-body { width: 100%; }
    #plan-filter { height: 3; }
    .question { text-style: bold; margin-bottom: 1; }
    .detail { color: $text-muted; margin-bottom: 1; }
    #confirm-scroll .detail { margin-bottom: 0; }
    .buttons { height: auto; align-horizontal: right; margin-top: 1; }
    .switch-row { height: auto; margin-top: 1; }
    .switch-label { width: 1fr; padding: 1 1 0 1; }
    #unis { height: auto; max-height: 8; max-width: 80; }
    .buttons Button { margin-left: 2; }
    .dim { color: $text-muted; }
    .error { color: $error; }
    #course-select { height: auto; max-height: 20; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.cfg: Config | None = None
        self.config_error = ""
        self._status: tuple[float, dict] | None = None  # (time, remote status)
        self.updated_from: str | None = None  # this version sorts synced files differently
        self.status_fetching = False
        self.status_generation = 0

    STATUS_TTL = 300  # seconds; the home screen must not hammer Stud.IP
    OFFLINE_TTL = 60  # not reachable: try again after a minute, not on every screen change

    def status_cache(self) -> dict | None:
        if self._status:
            ttl = self.OFFLINE_TTL if self._status[1].get("offline") else self.STATUS_TTL
            if time.monotonic() - self._status[0] < ttl:
                return self._status[1]
        return None

    def set_status_cache(self, remote: dict) -> None:
        self._status = (time.monotonic(), remote)

    def invalidate_status(self, *, remote: bool = True) -> None:
        if remote:
            self._status = None
        self.status_generation += 1  # a fetch already running must not cache old numbers

    def on_mount(self) -> None:
        from ..report import setup_file_logging

        with contextlib.suppress(OSError):  # "details in the log" holds in the UI too
            setup_file_logging(paths.log_file(), verbose=False)
        self.reload_config()
        if self.cfg is None and not paths.config_file().exists():
            self.push_screen(SetupScreen())
            return
        self.push_screen(HomeScreen())

    def watch_theme(self, theme: str) -> None:
        """Course colours follow the theme: darker ones on a light background."""
        current = self.get_theme(theme)
        use_light_colors(current is not None and not current.dark)

    def reload_config(self) -> None:
        try:
            self.cfg = load(paths.config_file())
            self.config_error = ""
            set_course_order(list(self.cfg.courses))
            load_course_groups()
            if self.cfg.ui_theme in THEMES or self.cfg.ui_theme in self.available_themes:
                self.theme = self.cfg.ui_theme
        except ConfigError as exc:
            self.cfg = None
            self.config_error = "; ".join(exc.problems)

    def finish_setup(self) -> None:
        self.reload_config()
        self.switch_screen(HomeScreen())
        self.notify("Setup done. Press s to sync, r for rule suggestions.")

    def refresh_home(self, remote_changed: bool = False) -> None:
        if remote_changed:
            self.invalidate_status()
        for screen in self.screen_stack:
            if isinstance(screen, HomeScreen):
                screen.refresh_status()

    def go_home(self) -> None:
        """Close every screen above the home screen (e.g. the config became invalid)."""
        while len(self.screen_stack) > 1 and not isinstance(self.screen, HomeScreen):
            self.pop_screen()
        self.refresh_home()

    def action_show_help(self) -> None:
        if not isinstance(self.screen, HelpScreen):
            self.push_screen(HelpScreen())

    def action_open_settings(self) -> None:
        """Settings from every screen (","); never stacked twice."""
        if isinstance(self.screen, SettingsScreen):
            return
        self.open_action("comma")

    def make_client(self, **options: float) -> StudipClient:
        """A client for the UI; ``max_retries``/``timeout`` for answers that may fail fast."""
        assert self.cfg is not None
        password = auth.get_password(self.cfg.base_url, self.cfg.username)
        return StudipClient(self.cfg.base_url, self.cfg.username, password, **options)  # type: ignore[arg-type]

    def open_action(self, key: str) -> None:
        factory = next((f for k, _, _, f in ACTIONS if k == key), None)
        if factory is None:
            return
        if self.cfg is None and key != "d":
            self.notify("The config has a problem - press e to open it.", severity="error")
            return
        if (
            self.cfg is not None
            and key in NEEDS_LOGIN
            and not auth.has_password(self.cfg.base_url, self.cfg.username)
        ):
            self.ask_password(lambda: self.push_screen(factory()))
            return
        self.push_screen(factory())

    def ask_password(self, then: Callable[[], object], error: str = "") -> None:
        assert self.cfg is not None
        cfg = self.cfg

        def finish_ok(password: str) -> None:
            try:
                auth.set_password(cfg.base_url, cfg.username, password)
            except auth.AuthError as exc:
                if auth.keychain_problem() is None:  # a keychain exists but refused
                    self.notify(str(exc), severity="error", timeout=20)
                    return
                # no keychain at all: use the password for this run, ask at the next start
                auth.remember_for_session(cfg.base_url, cfg.username, password)
                self.notify(
                    "No keychain on this computer: the password is used until you quit "
                    "and asked for at the next start.",
                    severity="warning",
                    timeout=10,
                )
            paths.auth_pause_file().unlink(missing_ok=True)  # resume auto-sync
            self.refresh_home(remote_changed=True)
            then()

        def verify(password: str) -> None:
            try:
                with StudipClient(
                    cfg.base_url, cfg.username, password, max_retries=1, timeout=15
                ) as client:
                    client.me()
            except AuthFailed:
                _to_ui(self, self.ask_password, then, "Wrong username or password.")
                return
            except ApiError as exc:
                _to_ui(self, self.notify, str(exc), severity="error")
                return
            _to_ui(self, finish_ok, password)

        def got(password: str | None) -> None:
            if not password:
                return
            self.notify("Checking login…", timeout=3)
            threading.Thread(target=verify, args=(password,), daemon=True).start()

        self.push_screen(PasswordScreen(cfg, error), got)

    def _fatal_error(self) -> None:
        """Like Textual's own handler, but never renders local variables."""
        import rich
        from rich.segment import Segments
        from rich.traceback import Traceback

        self.bell()
        traceback = Traceback(show_locals=False, width=None, suppress=[rich])
        self._exit_renderables.append(
            Segments(self.console.render(traceback, self.console.options))
        )
        self._close_messages_no_wait()


def run_tui() -> None:
    StudipRouterApp().run()
