"""Shared screen base, display helpers and navigation constants."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

from rich.cells import cell_len, set_cell_size
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import (
    ProgressBar,
    Static,
)

from .. import auth, paths
from ..api import ApiError, AuthFailed, StudipClient
from ..config import Config
from ..planner import Action, Kind
from ..report import esc, summarize
from ..state import StateError
from ..sync import (
    SyncPlan,
)

WORDMARK = "[b]Stud[#ff8080].[/]IP[/b]  Router"


def backup_name(cfg: Config) -> str:
    """Actual backup filename next to the active profile's config."""
    return f"{cfg.path.name}.bak"


def open_path(path: Path, *, reveal: bool = False) -> str | None:
    """Open ``path`` (or reveal it in its parent folder) without corrupting the TUI.

    Returns an error message if opening failed, or None on success.
    """
    if not path.exists():
        return "The file or folder is no longer there (moved or deleted)."
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(path)] if reveal else ["open", str(path)]
    else:
        opener = shutil.which("xdg-open")
        if opener is None:
            return f"No file opener found (xdg-open missing). Path: {path}"
        target = path.parent if (reveal and path.is_file()) else path
        cmd = [opener, str(target)]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        return f"Could not open {path.name}: {exc}"
    return None


def clip(text: str, width: int) -> str:
    """Cut long names for display: "Introduction to Quantum Coo…"."""
    if cell_len(text) <= width:
        return text
    if width < 3:
        return set_cell_size(text, max(width, 0))
    left = (width - 1) // 2
    tail = text
    while cell_len(tail) > width - left - 1:
        tail = tail[1:]
    return set_cell_size(text, left).rstrip() + "…" + tail


def plural(n: int, word: str, many: str = "") -> str:
    """ "[b]3[/b] files" - the number bold, the noun pluralised."""
    return f"[b]{n}[/b] {word if n == 1 else (many or word + 's')}"


def rel(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


RUNNABLE = frozenset(
    [
        ".app",
        ".command",
        ".tool",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".csh",
        ".py",
        ".pyw",
        ".rb",
        ".pl",
        ".jar",
        ".desktop",
        ".run",
        ".bin",
        ".appimage",
        ".exe",
        ".msi",
        ".bat",
        ".cmd",
        ".com",
        ".ps1",
        ".vbs",
        ".scpt",
        ".applescript",
        ".workflow",
        ".pkg",
        ".mpkg",
        ".terminal",
        ".webloc",
        ".inetloc",
        ".url",
    ]
)

DOCUMENTS = frozenset(
    {
        ".pdf",
        ".txt",
        ".md",
        ".csv",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".doc",
        ".docx",
        ".ppt",
        ".pptx",
        ".xls",
        ".xlsx",
        ".odt",
        ".ods",
        ".odp",
    }
)


class View(Screen):
    """Full-screen view: title bar, Esc/q back, j/k move."""

    BINDINGS: ClassVar = [
        Binding("escape,q", "app.pop_screen", "Back"),
        Binding("comma", "app.open_settings", "Settings"),
        Binding("question_mark", "app.show_help", "Help", show=False),  # "? everywhere"
        Binding("j", "cursor('down')", show=False),
        Binding("k", "cursor('up')", show=False),
    ]
    TITLE = ""
    HINT = ""

    def compose_header(self) -> ComposeResult:
        hint = f"  [dim]{esc(self.HINT)}[/dim]" if self.HINT else ""
        yield Static(f" [b]{esc(self.TITLE)}[/b]{hint}", classes="view-title")
        busy = ProgressBar(id="busy", show_eta=False, show_percentage=False)
        busy.display = False
        yield busy

    # Progress while waiting for Stud.IP. Safe to call from worker threads.
    def busy(self, done: int | None = None, total: int | None = None, text: str = "") -> None:
        """Show the bar: with a total it fills up, without one it pulses."""
        self._call(self._busy, done, total, text)

    def idle(self) -> None:
        self._call(self._idle)

    def _call(self, fn, *args, **kwargs) -> None:
        import contextlib
        import threading

        if threading.current_thread() is threading.main_thread():
            if self.is_mounted:
                fn(*args, **kwargs)
        else:
            loop = getattr(self.app, "_loop", None)
            if not self.app.is_running or loop is None or loop.is_closed():
                return
            with contextlib.suppress(RuntimeError):
                self.app.call_from_thread(self._safe_ui, fn, args, kwargs)

    def _safe_ui(self, fn, args: tuple, kwargs: dict) -> None:
        if self.is_mounted:
            fn(*args, **kwargs)

    def _busy(self, done: int | None, total: int | None, text: str) -> None:
        bar = self.query_one("#busy", ProgressBar)
        bar.display = True
        bar.update(total=total, progress=done or 0)
        if text:
            self.status(text)

    def _idle(self) -> None:
        self.query_one("#busy", ProgressBar).display = False

    def counted(self, items: list, label=lambda item: str(item)):
        """Iterate ``items`` and move the bar: "Reading 3/8: Quantum Cooking…"."""
        try:
            for index, item in enumerate(items):
                self.busy(
                    index,
                    len(items),
                    f"Reading [b]{index + 1}/{len(items)}[/b]: {esc(clip(label(item), 50))}…",
                )
                yield item
        finally:  # also when the caller stops early or fails: never a stuck bar
            self.idle()

    def short_paths(self, text: str) -> str:
        """Error texts name absolute paths; inside the sync folder the rest is enough."""
        root = str(self.cfg.root)
        return text.replace(root + "/", "").replace(str(Path.home()), "~")

    @property
    def cfg(self) -> Config:
        return self.app.cfg  # type: ignore[attr-defined]

    def client(self, **options: float) -> StudipClient:
        return self.app.make_client(**options)  # type: ignore[attr-defined]

    def check_login(self, exc: Exception) -> None:
        """From a worker: a rejected or missing login prompts for the password."""
        if isinstance(exc, AuthFailed):
            self._call(self._login_rejected)
        elif isinstance(exc, auth.AuthError):
            self._call(self._login_needed, str(exc))

    def _login_needed(self, reason: str) -> None:
        self.app.ask_password(self.after_login, reason)  # type: ignore[attr-defined]

    def _login_rejected(self) -> None:
        pause = paths.auth_pause_file()
        pause.parent.mkdir(parents=True, exist_ok=True)
        pause.write_text("login failed\n")
        self.app.ask_password(  # type: ignore[attr-defined]
            self.after_login, "Stud.IP rejected the stored password; auto-sync is paused."
        )

    def after_login(self) -> None:
        """Runs after a successful login following a rejected one."""

    def _show_worker_error(self, message: str) -> None:
        if self.query("#status"):
            self.status(message)
        else:
            self.notify(message, severity="error")

    def handle_worker_error(self, exc: Exception) -> str:
        """Handle expected worker exceptions cleanly without crashing the app."""
        self.idle()
        if isinstance(exc, (ApiError, auth.AuthError)):
            self.check_login(exc)
        if isinstance(exc, (StateError, auth.AuthError)):
            msg = f"[red]✗ {esc(exc)}[/red]"
        else:
            msg = error_text(exc)
        self._call(self._show_worker_error, msg)
        return msg

    def action_cursor(self, direction: str) -> None:
        focused = self.focused
        method = getattr(focused, f"action_cursor_{direction}", None) or getattr(
            focused, f"action_scroll_{direction}", None
        )
        if method:
            method()

    def status(self, text: str, widget_id: str = "status") -> None:
        found = self.query(f"#{widget_id}")
        if found:  # views without a status line show progress in the bar only
            found.first(Static).update(text)


def course_status(plan: SyncPlan) -> str:
    checked = len(plan.plans)
    total = checked + plan.unavailable
    return f"{checked} of {total} {'course' if total == 1 else 'courses'} checked"


def course_warnings(plan: SyncPlan) -> list[str]:
    warnings = []
    for reason, names in (
        ("Could not read", [n for n, _ in plan.errors]),
        ("Access denied", plan.closed),
        ("No longer listed", [c.name or c.target for c in plan.missing]),
    ):
        if names:
            warnings.append(f"! {reason}: {esc(', '.join(names))}")
    return warnings


def file_label(name: str, width: int) -> str:
    """Keep the distinguishing number even when the middle would be clipped."""
    import re

    short = clip(name, width)
    numbers = re.findall(r"\d+", name)
    missing = [n for n in numbers if n not in short]
    if missing:
        prefix = " ".join(missing) + " · "
        if len(prefix) + 8 <= width:
            return prefix + clip(name, width - len(prefix))
    return short


def planned_label(a: Action) -> str:
    if is_default_routed(a):
        return "! Check"
    return {
        Kind.DOWNLOAD: "+ New",
        Kind.NEW_VERSION: "↻ Version",
        Kind.OVERWRITE: "↻ Replace",
        Kind.ERROR: "! Error",
        Kind.SKIP: "- Skip",
        Kind.REFRESH: "Metadata",
        Kind.ADOPT: "On disk",
        Kind.MOVE: "Rename",
        Kind.MKDIR: "+ Folder",
        Kind.UNZIP: "Extract",
    }[a.kind]


def plan_summary(plan: SyncPlan, *, limit: int = 3, width: int = 68) -> str:
    """A compact confirmation. The preview retains all rows and full details."""
    counts = summarize(plan)
    parts = []
    for key, label in (
        ("download", "new"),
        ("new-version", "new version"),
        ("overwrite", "to replace"),
        ("adopt", "on disk"),
        ("mkdir", "folder"),
        ("error", "problem"),
        ("refresh", "metadata only"),
        ("rename", "to rename"),
        ("unzip", "to extract"),
    ):
        if n := counts.get(key):
            if key in ("new-version", "mkdir", "error") and n != 1:
                label += "s"
            parts.append(f"[b]{n} {label}[/b]")
    if default := counts.get("default-routed"):
        parts.append(f"! {default} to the default folder")
    if skipped := sum(skipped_reasons(plan).values()):
        parts.append(f"{skipped} skipped")
    lines = [" · ".join(parts) or "nothing to do"]
    if plan.unavailable:
        lines.extend([course_status(plan), *course_warnings(plan)])
    elif len(plan.plans) == 1:
        c = plan.plans[0].course
        lines.append(esc(clip(c.name or c.target, width)))
    items = [(p, a) for p in plan.plans for a in p.actions if a.kind not in (Kind.SKIP, Kind.ERROR)]
    items.sort(key=lambda pair: not is_default_routed(pair[1]))
    for p, a in items[:limit]:
        local = rel(a.dest, p.course_dir) if a.dest else (a.file.name if a.file else "")
        prefix = f"{clip(Path(p.course.target).name, 12)} · " if len(plan.plans) > 1 else ""
        label = f"{planned_label(a)}  {prefix}"
        lines.append(esc(label + file_label(local, max(10, width - cell_len(label)))))
    if len(items) > limit:
        lines.append(f"… {len(items) - limit} more")
    return "\n".join(lines)


def plan_summary_short(plan: SyncPlan) -> str:
    """Headline of the preview (markup): "[b]3 new[/b] files · [b]1 updated[/b]"."""
    counts = summarize(plan)
    new = counts.get("download", 0)
    updated = counts.get("new-version", 0) + counts.get("overwrite", 0)
    parts = []
    if new:
        parts.append(f"[b]{new} new[/b] file" + ("s" if new != 1 else ""))
    if updated:
        parts.append(f"[b]{updated} updated[/b]")
    other = sum(counts.get(k, 0) for k in ("adopt", "refresh", "rename", "mkdir", "unzip"))
    if other and not parts:
        parts.append(plural(other, "small change"))
    return " · ".join(parts) or "nothing to download"


def skipped_reasons(plan: SyncPlan) -> dict[str, int]:
    """Why files are not downloaded, most frequent first: {"too large": 3, ...}."""
    reasons: dict[str, int] = {}
    for p in plan.plans:
        for a in p.actions:
            if a.kind is Kind.SKIP:
                reasons[a.reason or "skipped"] = reasons.get(a.reason or "skipped", 0) + 1
    return dict(sorted(reasons.items(), key=lambda kv: -kv[1]))


def is_default_routed(action: Action) -> bool:
    return bool(action.route and action.route.by_default and action.kind is Kind.DOWNLOAD)


def error_text(exc: Exception) -> str:
    """An API problem for a status line: plain words for the usual causes."""
    from ..api import Unreachable

    if isinstance(exc, Unreachable):
        return (
            "[red]✗ Stud.IP is not reachable[/red] - no internet, or does your university "
            "need its VPN? [dim]Ctrl+R tries again · details in the log[/dim]"
        )
    return f"[red]✗ {esc(exc)}[/red]"


def is_program(name: str) -> bool:
    """A program or script: downloaded like any file, never opened from the UI."""
    return Path(name).suffix.casefold() in RUNNABLE


def why(action: Action) -> tuple[str, str]:
    """(text, style) for the "Why" column: what placed the file, or what went wrong."""
    route = action.route
    if action.kind is Kind.ERROR:
        return action.reason, "red"
    if action.kind is Kind.SKIP:
        return action.reason or "skipped", "dim"
    if is_default_routed(action):
        program = " · program" if action.file and is_program(action.file.name) else ""
        return f"nothing matched{program}", "yellow"
    extra = f" · {action.reason or action.note}" if (action.reason or action.note) else ""
    if action.unzips:
        extra += " · unzip"
    if action.file is not None and is_program(action.file.name):
        extra += " · program"
    if route and route.rule_id and route.rule_id.startswith("auto:"):
        return f"by {route.why or 'folder name'}{extra}", "dim"
    if route and route.rule_id:
        return f"your rule {route.rule_id}{extra}", "dim"
    return extra.lstrip(" ·"), "dim"


def _names(actions: list[Action], limit: int = 8) -> str:
    names = [a.file.name for a in actions if a.file][:limit]
    more = len(actions) - len(names)
    return ", ".join(names) + (f" … +{more}" if more > 0 else "")


EXCLUDE = "\0exclude"  # cannot be a folder name

NEW_FOLDER = "\0new"

NO_MERGE = "\0none"


def short_path(text: str) -> str:
    """Long iCloud and home paths in a text, readable: "iCloud Drive/Uni/…", "~/…"."""
    home = str(Path.home())
    icloud = f"{home}/Library/Mobile Documents/com~apple~CloudDocs"
    return text.replace(icloud, "iCloud Drive").replace(home, "~")
