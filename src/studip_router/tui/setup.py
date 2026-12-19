"""First-run setup inside the TUI (the same as `studip init`).

Four short steps, each prefilled with a good guess: log in (pick the university
or paste any Stud.IP address); pick the folder with the course folders (found by
looking for folders named like your courses); choose the courses, their folder
names and the structure new course folders get; check the defaults and save.
"""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path
from typing import ClassVar

from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import (
    Button,
    Footer,
    Input,
    Label,
    OptionList,
    ProgressBar,
    SelectionList,
    Static,
    Switch,
)
from textual.widgets.option_list import Option

from .. import auth, instances, paths, schedule
from ..api import ApiError, AuthFailed, StudipClient, base_url_problem, normalize_base_url
from ..config import DEFAULT_COURSE_FOLDERS, ConfigError, parse, unsafe_folder
from ..config_io import write_private
from ..fsutil import sanitize_filename
from ..models import Course, Semester
from ..report import esc
from ..wizard import (
    CourseChoice,
    create_course_folder,
    detect_course_folders,
    detect_default_target,
    display_path,
    find_roots,
    home_path,
    local_course_folders,
    new_root,
    newest_semester_course,
    offered_courses,
    propose_target,
    render_config,
    unique_course_folder_names,
)
from .common import WORDMARK, plural
from .widgets import ConfirmScreen, TextScreen

AUTO_SYNC_MINUTES = 120  # the interval the setup offers; Settings has the others


def _diagnose(base_url: str) -> str:
    """Why logging in failed, in words: no password is sent for this check."""
    import httpx

    from ..api import ssl_context

    try:
        r = httpx.get(
            base_url + "/jsonapi.php/v1/discovery",
            timeout=15,
            follow_redirects=True,
            verify=ssl_context(),
        )
    except Exception:  # a diagnosis, best effort: never worse than no hint
        return "[dim]The address cannot be reached. Is it the address of your Stud.IP?[/dim]"
    if r.status_code == 404:
        # A 404 also comes from a wrong address: only blame the JSON:API when the
        # address itself answers like a Stud.IP.
        try:
            start = httpx.get(
                base_url + "/index.php", timeout=15, follow_redirects=True, verify=ssl_context()
            )
            is_studip = start.status_code == 200 and "stud.ip" in start.text[:20000].casefold()
        except Exception:
            is_studip = False
        if not is_studip:
            return (
                "[yellow]No Stud.IP answers at this address.[/yellow] [dim]Open your "
                "Stud.IP in the browser and copy the address from there.[/dim]"
            )
        return (
            "[yellow]Your university has not enabled the JSON:API of Stud.IP[/yellow] - "
            "studip-router needs it. [dim]Ask the Stud.IP admins to turn it on.[/dim]"
        )
    if r.status_code not in (200, 401):
        return f"[dim]The JSON:API answered HTTP {r.status_code}; try again later.[/dim]"
    return "[dim]The JSON:API is reachable; the answer to the login was unexpected.[/dim]"


def _split(text: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in text.split(",") if p.strip())


def _looks_like_address(text: str) -> bool:
    return "." in text or "/" in text or ":" in text


class SetupScreen(Screen):
    BINDINGS: ClassVar = [
        Binding("escape", "back", "Back"),
        Binding("question_mark,f1", "app.show_help", "Help", show=False),
        Binding("r", "rename", "Folder name", show=False),
        Binding("a", "toggle_all", "All / none", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.courses: list[Course] = []
        self.targets: list[str | None] = []  # existing folder per course
        self.names: list[str] = []  # folder name for a course without one
        self.semester = ""
        self.current: Semester | None = None
        self.upcoming: Semester | None = None
        self.root_paths: list[Path] = []
        self.root: Path | None = None
        self.home = Path.home()
        self.matches: list[tuple[str, str]] = []
        self.keychain_missing = False
        self._drafts: dict[Path, tuple[dict[str, tuple[bool, str]], str, str]] = {}

    def action_back(self) -> None:
        """Esc goes one step back, as everywhere else; on step 1 it asks before quitting."""
        steps = [self.query_one(f"#step{i}") for i in (1, 2, 3, 4)]
        shown = next((i for i, s in enumerate(steps) if s.display), 0)
        if shown == 0:

            def confirmed(ok: bool | None) -> None:
                if ok:
                    self.app.exit()

            self.app.push_screen(
                ConfirmScreen("Quit the setup?", "Nothing is saved yet."), confirmed
            )
            return
        if shown == 2 and self.root is not None:
            selected = set(self.query_one(SelectionList).selected)
            self._drafts[self.root] = (
                {c.id: (i in selected, self.names[i]) for i, c in enumerate(self.courses)},
                self.query_one("#course-folders", Input).value,
                self.query_one("#default-target", Input).value,
            )
        steps[shown].display = False
        steps[shown - 1].display = True
        focus = {0: "#url", 1: "#root-choices", 2: "#course-select"}[shown - 1]
        self.query_one(focus).focus()
        self.call_after_refresh(self._scroll_top)

    def _scroll_top(self) -> None:
        for form in self.query(".form"):
            if form.display:
                form.scroll_home(animate=False)

    def compose(self) -> ComposeResult:
        with Vertical(id="setup"):
            with Vertical(id="step1"):
                yield Static(f" {WORDMARK}   │   1/4  Log in", classes="view-title", id="welcome")
                with VerticalScroll(classes="form", can_focus=False):
                    yield Label("University name or Stud.IP address")
                    yield Input(placeholder="e.g. Göttingen  or  studip.uni-xyz.de", id="url")
                    unis = OptionList(id="unis")
                    unis.display = False
                    yield unis
                    yield Static(id="url-hint", classes="dim")
                    yield Label("Username  [dim](university login)[/dim]")
                    yield Input(id="username")
                    yield Label(
                        "Password  [dim](stays in your keychain)[/dim]", id="password-label"
                    )
                    yield Input(password=True, id="password")
                    yield Static(id="status", classes="status")
                    busy = ProgressBar(id="busy", show_eta=False, show_percentage=False)
                    busy.display = False
                    yield busy
                with Horizontal(classes="buttons"):
                    yield Button("Connect", variant="primary", id="connect")
            with Vertical(id="step2"):
                yield Static(" [b]2/4  Choose the main folder[/b]", classes="view-title")
                with VerticalScroll(classes="form", can_focus=False):
                    yield Static(id="root-title")
                    yield OptionList(id="root-choices")
                    yield Label("Folder  [dim](created if it does not exist)[/dim]")
                    yield Input(id="root")
                    yield Static(id="root-status", classes="status")
                with Horizontal(classes="buttons"):
                    yield Button("Back", id="back2")
                    yield Button("Next", variant="primary", id="next")
            with Vertical(id="step3"):
                yield Static(" [b]3/4  Choose courses · Space selects[/b]", classes="view-title")
                with VerticalScroll(classes="form", can_focus=False):
                    yield SelectionList[int](id="course-select")
                    with Horizontal(classes="buttons"):
                        yield Button("Rename (r)", id="rename-folder")
                        yield Button("All / none (a)", id="toggle-all")
                    yield Label("Subfolders of a new course folder  [dim](comma separated)[/dim]")
                    yield Input(id="course-folders")
                    yield Label("Folder for everything else")
                    yield Input(id="default-target")
                with Horizontal(classes="buttons"):
                    yield Button("Back", id="back3")
                    yield Button("Next", variant="primary", id="next3")
            with Vertical(id="step4"):
                yield Static(" [b]4/4  Review and save[/b]", classes="view-title")
                with VerticalScroll(classes="form", can_focus=False):
                    yield Static(id="setup-summary")
                    with Horizontal(classes="switch-row"):
                        yield Switch(value=False, id="auto-sync")
                        yield Static(id="auto-sync-label", classes="switch-label")
                    with Horizontal(classes="switch-row"):
                        yield Switch(value=True, id="notify")
                        yield Static(
                            "Notify me about new files and problems  "
                            "[dim](after background syncs)[/dim]",
                            classes="switch-label",
                        )
                    with Horizontal(classes="switch-row"):
                        yield Switch(value=True, id="skip-large")
                        yield Static(
                            "Skip videos and files over 200 MB  [dim](lecture recordings)[/dim]",
                            classes="switch-label",
                        )
                    yield Static(
                        "[dim]Also set: a file changed on Stud.IP is saved as [b]name_v2.pdf[/b], "
                        "old copies stay · ZIP archives stay packed.[/dim]",
                        classes="status",
                    )
                with Horizontal(classes="buttons"):
                    yield Button("Back", id="back4")
                    yield Button("Save", variant="primary", id="save")
        yield Footer()

    def on_mount(self) -> None:
        for step in ("#step2", "#step3", "#step4"):
            self.query_one(step).display = False
        self.query_one("#url", Input).focus(scroll_visible=False)
        self.call_after_refresh(self._scroll_top)

    @on(Button.Pressed, "#back2, #back3, #back4")
    def _back_button(self) -> None:
        self.action_back()

    @on(Button.Pressed, "#rename-folder")
    def _rename_button(self) -> None:
        self._rename_highlighted()

    @on(Button.Pressed, "#toggle-all")
    def _toggle_all_button(self) -> None:
        self._toggle_all_courses()

    @on(Input.Submitted)
    def next_field(self, event: Input.Submitted) -> None:
        if event.input.id == "password":
            self.connect()
        elif event.input.id == "root":
            self.choose_root()
        elif event.input.id == "url" and self.matches and self.query_one("#unis").display:
            self._pick_uni(0)
        elif event.input.id == "course-folders":
            self.query_one("#default-target", Input).focus()
        elif event.input.id == "default-target":
            self.show_defaults()
        else:
            self.focus_next()

    # -- step 1: log in -------------------------------------------------------------

    @on(Input.Changed, "#url")
    def url_changed(self, event: Input.Changed) -> None:
        unis = self.query_one("#unis", OptionList)
        text = event.value.strip()
        self.matches = [] if _looks_like_address(text) else instances.search(text)
        unis.clear_options()
        if self.matches:
            unis.add_options([Option(f"{esc(n)}  [dim]{esc(u)}[/dim]") for n, u in self.matches])
            unis.highlighted = 0
        unis.display = bool(self.matches)
        hint = ""
        if text and not self.matches and not _looks_like_address(text):
            hint = "Not in the list - paste the address of your Stud.IP from the browser."
        elif _looks_like_address(text):
            cleaned = normalize_base_url(text)
            if cleaned.rstrip("/") != text.rstrip("/") and cleaned != "https://" + text.rstrip("/"):
                hint = f"Uses {cleaned}"
            if name := instances.name_for(cleaned):
                hint = f"✓ {name}" + (f" - uses {cleaned}" if hint else "")
        self.query_one("#url-hint", Static).update(f"[dim]{esc(hint)}[/dim]" if hint else "")

    @on(OptionList.OptionSelected, "#unis")
    def uni_selected(self, event: OptionList.OptionSelected) -> None:
        self._pick_uni(event.option_index)

    def _pick_uni(self, index: int) -> None:
        name, url = self.matches[index]
        url_input = self.query_one("#url", Input)
        url_input.value = url  # hides the list (an address)
        self.query_one("#url-hint", Static).update(f"[dim]✓ {esc(name)}[/dim]")
        self.query_one("#username", Input).focus()

    def on_key(self, event: events.Key) -> None:
        """↓ in the address field moves into the list of universities; ↑ at top returns."""
        unis = self.query_one("#unis", OptionList)
        if event.key == "down" and self.focused is self.query_one("#url") and unis.display:
            unis.focus()
            event.stop()
        elif event.key == "up" and self.focused is unis and (unis.highlighted or 0) == 0:
            self.query_one("#url", Input).focus()
            event.stop()

    @on(Button.Pressed, "#connect")
    def connect(self) -> None:
        values = {k: self.query_one(f"#{k}", Input).value.strip() for k in ("url", "username")}
        values["password"] = self.query_one("#password", Input).value
        if self.matches and not _looks_like_address(values["url"]):
            values["url"] = self.matches[0][1]  # typed a name: the first match
        if not all(values.values()):
            self._status("[yellow]Please fill in all fields.[/yellow]")
            return
        values["url"] = normalize_base_url(values["url"])
        if problem := base_url_problem(values["url"]):
            self._status(f"[yellow]The address {esc(problem)}.[/yellow]")
            return
        self.query_one("#url", Input).value = values["url"]
        self.keychain_missing = (
            not os.environ.get("STUDIP_ROUTER_PASSWORD") and auth.keychain_problem() is not None
        )
        self._status("Connecting…")
        bar = self.query_one("#busy", ProgressBar)
        bar.update(total=None)
        bar.display = True
        self._connect(values)

    def _status(self, text: str) -> None:
        status = self.query_one("#status", Static)
        status.update(text)
        # small terminals: the message and the button right below it stay in view
        self.query_one("#connect", Button).scroll_visible(animate=False)

    def _hide_busy(self) -> None:
        self.query_one("#busy", ProgressBar).display = False

    @work(thread=True, exclusive=True)
    def _connect(self, values: dict[str, str]) -> None:
        try:
            self._connect_and_look(values)
        finally:
            self.app.call_from_thread(self._hide_busy)

    def _connect_and_look(self, values: dict[str, str]) -> None:
        try:
            with StudipClient(values["url"], values["username"], values["password"]) as client:
                me = client.me()
                courses, current, upcoming = offered_courses(client, me["id"])
        except AuthFailed:
            self.app.call_from_thread(self._status, "[red]Wrong username or password.[/red]")
            return
        except ApiError as exc:
            hint = _diagnose(values["url"])
            self.app.call_from_thread(self._status, f"[red]{esc(exc)}[/red]\n{hint}")
            return
        except Exception as exc:  # unexpected answer: report it, never crash with locals
            self.app.call_from_thread(
                self._status,
                f"[red]Unexpected answer from Stud.IP ({esc(type(exc).__name__)}).[/red]",
            )
            return
        self.values = values
        self.current, self.upcoming = current, upcoming
        # Setting up shortly before a semester: its courses and its folder name.
        chosen_semester = upcoming or current
        self.semester = chosen_semester.title if chosen_semester is not None else ""
        self.app.call_from_thread(self._status, "Looking for your course folders…")
        roots = find_roots([c.title for c in courses], self.home)
        self.app.call_from_thread(self.show_roots, courses, roots)

    # -- step 2: where the course folders are ----------------------------------------

    def show_roots(self, courses: list[Course], roots: list) -> None:
        self.courses = courses
        fresh = new_root(self.semester, self.home)
        self.root_paths = [r.path for r in roots]
        options = [Option(r.label(self.home, len(courses))) for r in roots]
        if fresh not in self.root_paths:
            self.root_paths.append(fresh)
            options.append(Option(f"{esc(display_path(fresh, self.home))}  [dim](new)[/dim]"))
        choices = self.query_one("#root-choices", OptionList)
        choices.clear_options()  # connecting again after Esc: never twice the options
        choices.add_options(options)
        found = bool(roots and roots[0].matches)
        where = esc(self.current.title) if self.current else ""
        if self.upcoming is not None:
            where += f" and {esc(self.upcoming.title)} [dim](starts soon)[/dim]"
        keychain = (
            "\n[yellow]No keychain on this computer:[/yellow] [dim]the password is not "
            "stored; studip-router asks for it at every start, and background sync "
            "is not available.[/dim]"
            if self.keychain_missing
            else ""
        )
        self.query_one("#root-title", Static).update(
            f"[b]✓ Connected[/b] - [b]{esc(len(courses))}[/b] courses in {where}"
            f"{keychain}\n\n"
            + (
                "[dim]Found: the first one already holds your courses.[/dim]"
                if found
                else "[dim]None found yet: start with a new folder.[/dim]"
            )
        )
        self.query_one("#root", Input).value = home_path(self.root_paths[0], self.home)
        self.query_one("#step1").display = False
        self.query_one("#step2").display = True
        choices.highlighted = 0
        choices.focus()

    @on(OptionList.OptionHighlighted, "#root-choices")
    def root_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.query_one("#root", Input).value = home_path(
            self.root_paths[event.option_index], self.home
        )

    @on(OptionList.OptionSelected, "#root-choices")
    def root_selected(self, event: OptionList.OptionSelected) -> None:
        self.query_one("#root", Input).value = home_path(
            self.root_paths[event.option_index], self.home
        )
        self.choose_root()

    @on(Button.Pressed, "#next")
    def choose_root(self) -> None:
        text = self.query_one("#root", Input).value.strip()
        if not text:
            self.query_one("#root-status", Static).update("[yellow]Choose a folder.[/yellow]")
            return
        root = Path(text).expanduser().resolve()
        if root.exists() and not root.is_dir():
            self.query_one("#root-status", Static).update(
                f"[yellow]{esc(text)} is a file.[/yellow]"
            )
            return
        if problem := unsafe_folder(str(root)):  # checked before anything is created
            self.query_one("#root-status", Static).update(
                f"[yellow]{esc(text)}: the course folder location {esc(problem)}.[/yellow]"
            )
            return
        self.values["root"] = home_path(root, self.home)
        self.show_courses(root)

    # -- step 3: courses and their folders ------------------------------------------

    def _label(self, i: int) -> str:
        course, target = self.courses[i], self.targets[i]
        where = f"→ {esc(target)}" if target else f"[yellow]→ new: {esc(self.names[i])}[/yellow]"
        semester = ""
        if self.upcoming is not None and course.start_semester is not None:
            semester = f"  [dim]{esc(course.semester_title)}[/dim]"
        return f"{esc(course.title)}{semester}  [dim]{where}[/dim]"

    def show_courses(self, root: Path) -> None:
        self.root = root
        folders = local_course_folders(root)
        self.targets = [propose_target(c.title, folders) for c in self.courses]
        self.names = unique_course_folder_names([c.title for c in self.courses])
        selection = self.query_one(SelectionList)
        saved, folders_text, default_text = self._drafts.get(root, ({}, "", ""))
        selection.clear_options()
        for i, course in enumerate(self.courses):
            # a course with a folder, and every course of the newest semester (new
            # courses have no folder yet); last semester's only with a folder
            ticked = bool(self.targets[i]) or (
                self.current is not None
                and newest_semester_course(course, self.current, self.upcoming)
            )
            if course.id in saved:
                ticked, self.names[i] = saved[course.id]
            selection.add_option((self._label(i), i, ticked))
        dirs = [root / t for t in self.targets if t]
        template = detect_course_folders(dirs) or DEFAULT_COURSE_FOLDERS
        self.query_one("#course-folders", Input).value = (
            folders_text if root in self._drafts else ", ".join(template)
        )
        default = detect_default_target(dirs) or (
            "Sonstiges" if "Sonstiges" in template else template[-1]
        )
        self.query_one("#default-target", Input).value = (
            default_text if root in self._drafts else default
        )
        self.query_one("#step2").display = False
        self.query_one("#step3").display = True
        selection.focus()
        self.call_after_refresh(self._scroll_top)

    def _rename_highlighted(self) -> None:
        selection = self.query_one(SelectionList)
        if not self.query_one("#step3").display:
            return
        i = selection.highlighted
        if i is None:
            return
        if self.targets[i]:
            self.notify(f"Uses the existing folder {esc(self.targets[i])}.")
            return

        def renamed(name: str | None) -> None:
            if not name:
                return
            self.names[i] = sanitize_filename(name)  # one folder name, never a path
            selection.replace_option_prompt_at_index(i, self._label(i))

        self.app.push_screen(
            TextScreen("Folder name", self.names[i], esc(self.courses[i].title)), renamed
        )

    def action_rename(self) -> None:
        if self.focused is not self.query_one(SelectionList):
            return
        self._rename_highlighted()

    def _toggle_all_courses(self) -> None:
        selection = self.query_one(SelectionList)
        if not self.query_one("#step3").display:
            return
        if len(selection.selected) == selection.option_count:
            selection.deselect_all()
        else:
            selection.select_all()

    def action_toggle_all(self) -> None:
        if self.focused is not self.query_one(SelectionList):
            return
        self._toggle_all_courses()

    @on(Button.Pressed, "#next3")
    def show_defaults(self) -> None:
        available = not self.keychain_missing
        switch = self.query_one("#auto-sync", Switch)
        switch.disabled = not available
        self.query_one("#auto-sync-label", Static).update(
            f"Sync in the background every {AUTO_SYNC_MINUTES // 60} h"
            + (
                "  [dim](installs a background job; off unless you turn it on)[/dim]"
                if available
                else "  [dim](needs a keychain for the password)[/dim]"
            )
        )
        selected = self.query_one(SelectionList).selected
        summary = [f"{plural(len(selected), 'active course')} · {esc(self.root)}"]
        for i in selected:
            summary.append(
                f"{esc(self.courses[i].title)} → {esc(self.targets[i] or self.names[i])}"
            )
        self.query_one("#setup-summary", Static).update("\n".join(summary))
        self.query_one("#step3").display = False
        self.query_one("#step4").display = True
        (switch if available else self.query_one("#notify", Switch)).focus()
        self.call_after_refresh(self._scroll_top)

    # -- step 4: defaults, then save ---------------------------------------------------

    @on(Button.Pressed, "#save")
    def save(self) -> None:
        root = Path(self.values["root"]).expanduser()
        selected = set(self.query_one(SelectionList).selected)
        template = _split(self.query_one("#course-folders", Input).value)
        default_target = self.query_one("#default-target", Input).value.strip() or "Sonstiges"
        auto_sync = self.query_one("#auto-sync", Switch).value and not self.keychain_missing
        choices = []
        to_create: list[str] = []
        for i, course in enumerate(self.courses):
            target = self.targets[i]
            if i in selected and target is None:
                target = self.names[i]
                if target not in to_create:
                    to_create.append(target)
            choices.append(
                CourseChoice(
                    course.id,
                    course.title,
                    course.semester_title,
                    target if i in selected else None,
                )
            )

        text = render_config(
            self.values["url"],
            self.values["username"],
            self.values["root"],
            choices,
            default_target,
            template,
            notify=self.query_one("#notify", Switch).value,
            skip_large=self.query_one("#skip-large", Switch).value,
        )
        try:  # the config must be valid before any folder is created
            parse(tomllib.loads(text), paths.config_file())
        except (ConfigError, tomllib.TOMLDecodeError) as exc:
            self.notify(f"Not saved: {esc(exc)}", severity="error", timeout=20)
            return

        def write(ok: bool | None = True) -> None:
            if not ok:
                return
            account = (self.values["url"], self.values["username"], self.values["password"])
            try:  # first, so a refusing keychain leaves no half-finished setup behind
                auth.set_password(*account)
            except auth.AuthError as exc:
                if auth.keychain_problem() is None:  # a keychain exists but refused
                    self.notify(esc(exc), severity="error", timeout=20)
                    return
                auth.remember_for_session(*account)  # no keychain: asked at every start
            try:
                root.mkdir(parents=True, exist_ok=True)
                for name in to_create:
                    create_course_folder(root, name, template)
            except OSError as exc:
                self.notify(f"Could not create the folders: {esc(exc)}", severity="error")
                return
            path = paths.config_file()
            try:
                paths.private_dir(path.parent)
                write_private(path, text)
            except OSError as exc:
                self.notify(f"Could not save config: {esc(exc)}", severity="error")
                return
            self.values.pop("password", None)  # stored in the keychain; drop the copy
            if auto_sync:
                try:
                    schedule.install(AUTO_SYNC_MINUTES, paths.profile())
                except (OSError, subprocess.CalledProcessError) as exc:
                    self.notify(
                        f"Auto-sync not installed: {esc(exc)} - Settings (,) tries again.",
                        severity="warning",
                        timeout=15,
                    )
            self.app.finish_setup()  # type: ignore[attr-defined]

        if to_create:
            inside = (
                f"in {esc(display_path(root, self.home))}, each with: {esc(', '.join(template))}"
            )
            self.app.push_screen(
                ConfirmScreen(f"Create {plural(len(to_create), 'course folder')}?", inside), write
            )
        else:
            write()
