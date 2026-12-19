"""Create a routing rule from a pending or already synced Stud.IP file."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .. import paths
from ..config import CourseConfig
from ..models import RemoteFile
from ..reorganize import remote_from_record
from ..report import esc
from ..rules import first_match, parse_rules
from ..state import State, StateError
from ..suggest import local_subdirs, name_pattern, rule_from_file
from ..tomlwrite import append_blocks, rule_block
from .common import NEW_FOLDER, View, plural
from .widgets import ChoiceScreen, ConfirmScreen, TextScreen


def choose_rule(
    view: View,
    course: CourseConfig,
    file: RemoteFile,
    done: Callable[[], None],
    *,
    stored: bool = False,
) -> None:
    cfg = view.cfg
    course_dir = cfg.course_dir(course)
    kinds: list[tuple[str, str]] = []
    if file.folder_path:
        kinds.append(("folder", f"All files in {esc(file.folder_path)}"))
    if pattern := name_pattern(file.name):
        kinds.append(("name", f"Names matching {esc(pattern)}"))
    if stored or not kinds:
        kinds.insert(0, ("file", f"Only this file · {esc(file.name)}"))

    def prepare(by: str, target: str) -> None:
        rule = rule_from_file(
            tuple(r.id for r in course.rules),
            file.folder_path,
            file.name,
            by,
            target,
            file_id=file.id,
        )
        parsed, problems = parse_rules([rule], "rule")
        if problems:
            view.notify(esc(problems[0]), severity="error")
            return
        if earlier := first_match(course.rules, file)[0]:
            view.notify(
                f"Already matched by {esc(earlier.id)}. Review moves or edit that rule.",
                severity="warning",
            )
            return
        try:
            with State(paths.state_db()) as state:
                records = state.for_course(course.id)
            affected = [
                f
                for record in records.values()
                if parsed[0].match.test(f := remote_from_record(record))[0]
                and not first_match(course.rules, f)[0]
            ]
        except (StateError, ValueError) as exc:
            view.notify(esc(exc), severity="error")
            return

        def write(ok: bool | None) -> None:
            if not ok or view.cfg is not cfg:
                return
            try:
                if not course_dir.is_dir():
                    raise ValueError("The course folder is missing.")
                directory = course_dir / target
                if not directory.resolve().is_relative_to(course_dir.resolve()):
                    raise ValueError("Choose a folder inside the course folder.")
                directory.mkdir(parents=True, exist_ok=True)
                append_blocks(
                    cfg.path,
                    [rule_block(course.id, rule, f"From {file.name}")],
                    "rule added in the TUI",
                )
                view.app.reload_config()  # type: ignore[attr-defined]
            except Exception as exc:
                view.notify(f"Could not add rule: {esc(exc)}", severity="error")
                return
            view.notify(f"Rule {esc(rule['id'])} saved → {esc(target)}")
            done()

        if stored or affected:
            detail = [f"{plural(len(affected), 'saved file')} matched · no files moved yet"]
            detail += [esc(f"{f.folder_path}/{f.name}".lstrip("/")) for f in affected]
            view.app.push_screen(
                ConfirmScreen(f"Save rule for {esc(target)}?", "\n".join(detail)), write
            )
        else:
            write(True)

    def typed(by: str, value: str | None) -> None:
        if value is None:
            return
        target = value.strip()
        if not target or ".." in Path(target).parts or Path(target).is_absolute():
            view.notify("Give a folder inside the course folder.", severity="error")
            return
        prepare(by, target)

    def target_chosen(by: str, target: str | None) -> None:
        if target == NEW_FOLDER:
            view.app.push_screen(
                TextScreen("New folder inside the course folder", "", esc(course_dir)),
                lambda value: typed(by, value),
            )
        elif target:
            prepare(by, target)

    def kind_chosen(by: str | None) -> None:
        if by is None:
            return
        choices = [(f, esc(f)) for f in local_subdirs(course_dir)]
        choices.append((NEW_FOLDER, "+ New folder…"))
        view.app.push_screen(
            ChoiceScreen(f"Into which folder of {esc(course.name or course.target)}?", choices),
            lambda target: target_chosen(by, target),
        )

    view.app.push_screen(ChoiceScreen("Create a rule for…", kinds, esc(file.name)), kind_chosen)
