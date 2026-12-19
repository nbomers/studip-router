"""Glue between API, config, state and planner: which courses, which semester."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from . import auth, paths
from .api import ApiError, AuthFailed, StudipClient
from .config import Config, CourseConfig
from .executor import Outcome, execute
from .fsutil import cleanup_stale_parts, exclusive_lock, path_problem, sanitize_filename
from .models import Course, Semester
from .planner import Action, CoursePlan, Kind, build_router, plan_course
from .postprocess import merge_pdfs
from .state import State

log = logging.getLogger(__name__)


def _implicit_target(title: str) -> str:
    """Folder below the sync root for a course that is not in the config.

    Always relative: a title "~" or "~user" must not expand to a home folder.
    """
    name = sanitize_filename(title)
    return "_" + name[1:] if name.startswith("~") else name


class CourseStatus(StrEnum):
    ACTIVE = "active"
    EXCLUDED = "excluded"
    UNCONFIGURED = "unconfigured"


@dataclass
class CourseEntry:
    course: Course
    config: CourseConfig | None

    @property
    def status(self) -> CourseStatus:
        if self.config is None:
            return CourseStatus.UNCONFIGURED
        return CourseStatus.EXCLUDED if self.config.exclude else CourseStatus.ACTIVE


@dataclass
class SyncPlan:
    semester: Semester | None
    plans: list[CoursePlan] = field(default_factory=list)
    unconfigured: list[Course] = field(default_factory=list)
    missing: list[CourseConfig] = field(default_factory=list)  # configured, not on Stud.IP
    errors: list[tuple[str, str]] = field(default_factory=list)  # (course, problem)
    warnings: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)  # courses whose files are closed to you

    @property
    def unavailable(self) -> int:
        return len(self.errors) + len(self.closed) + len(self.missing)

    @property
    def planning_errors(self) -> int:
        return sum(a.kind is Kind.ERROR for p in self.plans for a in p.actions)


def _norm_semester(title: str) -> str:
    t = title.strip().lower()
    t = re.sub(r"^(ws|wise|wintersemester)\b\.?", "wise", t)
    t = re.sub(r"^(ss|sose|sommersemester)\b\.?", "sose", t)
    return re.sub(r"\s+", " ", t)


def resolve_semester(client: StudipClient, wanted: str) -> Semester | None:
    """ "current" -> current semester, "all" -> None, otherwise match by title."""
    if wanted == "all":
        return None
    if wanted == "current":
        return client.current_semester()
    key = _norm_semester(wanted)
    for sem in client.semesters():
        if _norm_semester(sem.title) == key:
            return sem
    titles = ", ".join(s.title for s in client.semesters()[-6:])
    raise ApiError(f"unknown semester {wanted!r} (recent: {titles})")


UPCOMING_DAYS = 60  # courses of the next semester show up this long before it starts


def upcoming_semester(client: StudipClient, current: Semester) -> Semester | None:
    later = [s for s in client.semesters() if s.start > current.start]
    if not later:
        return None
    nxt = min(later, key=lambda s: s.start)
    now = datetime.now().astimezone()
    days = (nxt.start - now).days
    return nxt if 0 <= days <= UPCOMING_DAYS else None


def list_courses(
    client: StudipClient,
    cfg: Config,
    semester: Semester | None,
    *,
    strict: bool = False,
) -> tuple[list[CourseEntry], list[CourseConfig]]:
    """Courses relevant for ``semester`` (None: all).

    Configured courses are always included (a semester change must not silently
    stop syncing them, e.g. for retake exams) unless ``strict`` is set, which an
    explicit ``--semester`` does. Unconfigured courses of the next semester are
    included shortly before it starts.
    """
    user = client.me()
    courses = client.courses(user["id"])
    remote_ids = {c.id for c in courses}
    nxt = upcoming_semester(client, semester) if semester is not None and not strict else None

    def relevant(c: Course) -> bool:
        if semester is None or c.runs_in(semester) or (nxt and c.runs_in(nxt)):
            return True
        configured = cfg.courses.get(c.id)
        return bool(configured and not configured.exclude and not strict)

    entries = [CourseEntry(c, cfg.courses.get(c.id)) for c in courses if relevant(c)]
    entries.sort(key=lambda e: (e.status != CourseStatus.ACTIVE, e.course.title.casefold()))
    missing = [c for cid, c in cfg.courses.items() if cid not in remote_ids and not c.exclude]
    return entries, missing


def select_course(
    entries: list[CourseEntry],
    query: str,
    *,
    include_unconfigured: bool = False,
) -> CourseEntry:
    q = query.casefold()
    allowed = [
        e
        for e in entries
        if e.status is CourseStatus.ACTIVE
        or (include_unconfigured and e.status is CourseStatus.UNCONFIGURED)
    ]
    exact = [e for e in allowed if e.course.id == query]
    if exact:
        return exact[0]
    hits = [
        e
        for e in allowed
        if (
            q in e.course.title.casefold()
            or (e.config is not None and q in e.config.target.casefold())
            or e.course.id.startswith(query)
        )
    ]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ApiError(f"no active course matches {query!r}")
    names = ", ".join(e.course.title for e in hits)
    raise ApiError(f"{query!r} is ambiguous: {names}")


def build_plan(
    client: StudipClient,
    cfg: Config,
    state: State,
    *,
    semester_name: str | None = None,
    course_query: str | None = None,
    include_large: bool = False,
    on_course: Callable[[int, int, str], None] | None = None,
) -> SyncPlan:
    """Plan every selected course; ``on_course(done, total, title)`` reports progress."""
    semester = resolve_semester(client, semester_name or cfg.semester)
    strict = semester_name is not None or cfg.semester not in ("current", "all")
    entries, missing = list_courses(client, cfg, semester, strict=strict)
    result = SyncPlan(semester=semester, missing=missing)
    result.unconfigured = [e.course for e in entries if e.status is CourseStatus.UNCONFIGURED]

    selected: list[tuple[Course, CourseConfig, bool]] = [
        (e.course, e.config, False)
        for e in entries
        if e.status is CourseStatus.ACTIVE
        if e.config is not None
    ]
    if not cfg.only_configured_courses:  # sync everything into folders named like the course
        selected += [
            (c, CourseConfig(id=c.id, name=c.title, target=_implicit_target(c.title)), True)
            for c in result.unconfigured
        ]
        result.unconfigured = []
    if course_query:
        entry = select_course(
            entries, course_query, include_unconfigured=not cfg.only_configured_courses
        )
        selected = [s for s in selected if s[0].id == entry.course.id]

    for index, (course, course_cfg, implicit) in enumerate(selected):
        if on_course is not None:
            on_course(index, len(selected), course_cfg.name or course.title)
        try:
            files = client.files(course.id)
            if cfg.course_courseware(course_cfg):
                known = {f.id for f in files}
                files += [f for f in client.courseware_files(course.id) if f.id not in known]
            plan = plan_course(
                cfg,
                course_cfg,
                files,
                state.for_course(course.id),
                include_large=include_large,
                router=build_router(cfg, course_cfg, course.semester_title),
                fresh_since=semester.start if semester else None,
                create_course_dir=implicit,
                ignored=state.ignored_ids(),
                failures=state.failures(),
            )
        except AuthFailed:
            raise  # a rejected login is not retried for every course
        except ApiError as exc:
            if exc.no_access:  # files switched off for the course, or not for your role
                log.info("course %s: files closed (%s)", course.title, exc)
                result.closed.append(course_cfg.name or course.title)
                continue
            log.error("course %s failed: %s", course.title, exc, exc_info=True)
            result.errors.append((course_cfg.name or course.title, str(exc)))
            continue
        except Exception as exc:  # one broken course must not stop the others
            log.error("course %s failed: %s", course.title, exc, exc_info=True)
            result.errors.append((course_cfg.name or course.title, str(exc) or repr(exc)))
            continue
        result.plans.append(plan)
    result.warnings = list(client.warnings)
    return result


# -- running a plan (shared by CLI and TUI) ------------------------------------------


@dataclass
class MergeOutcome:
    course: str
    output: str
    written: bool
    reason: str


@dataclass
class RunResult:
    outcome: Outcome
    merges: list[MergeOutcome] = field(default_factory=list)
    interrupted: bool = False

    @property
    def merge_errors(self) -> int:
        return sum(m.reason.startswith("failed:") for m in self.merges)

    def new_by_course(self, sync_plan: SyncPlan) -> dict[str, int]:
        names = {p.course.id: p.course.name or p.course.target for p in sync_plan.plans}
        counts: dict[str, int] = {}
        for action in self.outcome.done:
            if action.transfers:
                label = names.get(action.course_id, action.course_id)
                counts[label] = counts.get(label, 0) + 1
        return counts


def execute_plan(
    sync_plan: SyncPlan,
    cfg: Config,
    state: State,
    client: StudipClient,
    on_progress: Callable[[Action], None] | None = None,
    on_course: Callable[[CoursePlan], None] | None = None,
    on_failed: Callable[[Action, str], None] | None = None,
    on_start: Callable[[Action], None] | None = None,
) -> RunResult:
    """Execute all course plans, then regenerate merged slide PDFs.

    Holds a per-profile lock: a second run (e.g. the scheduler while the UI
    syncs) fails fast with ``Locked`` instead of racing for the same files.
    """
    with exclusive_lock(paths.lock_file()):
        return _execute_locked(
            sync_plan, cfg, state, client, on_progress, on_course, on_failed, on_start
        )


def _execute_locked(
    sync_plan: SyncPlan,
    cfg: Config,
    state: State,
    client: StudipClient,
    on_progress: Callable[[Action], None] | None,
    on_course: Callable[[CoursePlan], None] | None,
    on_failed: Callable[[Action, str], None] | None = None,
    on_start: Callable[[Action], None] | None = None,
) -> RunResult:
    run_id = state.start_run("sync")
    result = RunResult(Outcome())
    try:
        for plan in sync_plan.plans:
            for directory, _, _ in os.walk(plan.course_dir):
                cleanup_stale_parts(Path(directory))
            todo = [a for a in plan.actions if a.kind not in (Kind.SKIP, Kind.ERROR)]
            if todo:
                if on_course:
                    on_course(plan)
                password = auth.get_pdf_password(
                    plan.course.id, base_url=cfg.base_url, username=cfg.username
                )
                part = execute(
                    plan, state, client.download, run_id, on_progress, password, on_failed, on_start
                )
                result.outcome.done += part.done
                result.outcome.failed += part.failed
                result.outcome.extracted += part.extracted
                result.outcome.unlocked += part.unlocked
                result.outcome.still_locked += part.still_locked
            # report deletions on Stud.IP once, not on every run
            state.mark_gone([r.file_id for r in plan.remote_deleted])
            if plan.reappeared:
                state.unmark_gone(plan.reappeared)
            if plan.folder_types:
                state.set_folder_types(plan.folder_types)
        result.merges = run_merges(cfg, state, [p.course for p in sync_plan.plans])
    except KeyboardInterrupt:
        result.interrupted = True
        state.finish_run(run_id, {"interrupted": True})
        raise
    except ApiError as exc:  # login rejected mid-run: stop instead of failing every file
        state.finish_run(run_id, {"aborted": str(exc)})
        raise
    summary = {
        "new": sum(1 for a in result.outcome.done if a.transfers),
        "adopted": sum(1 for a in result.outcome.done if a.kind is Kind.ADOPT),
        "failed": len(result.outcome.failed),
        "unlocked": len(result.outcome.unlocked),
        "course_errors": sync_plan.unavailable,
        "planning_errors": sync_plan.planning_errors,
        "merge_errors": result.merge_errors,
    }
    state.finish_run(run_id, summary)
    return result


def run_merges(
    cfg: Config, state: State, courses: list[CourseConfig], *, force: bool = False
) -> list[MergeOutcome]:
    results = []
    for course in courses:
        if course.merge is None or course.exclude:
            continue
        course_dir = cfg.course_dir(course)
        source_dir = course_dir / course.merge.source
        output = source_dir / course.merge.output
        label = course.name or course.target
        if problem := path_problem(output):
            results.append(MergeOutcome(label, str(output), False, f"failed: {problem}"))
            continue
        try:
            resolved_course = course_dir.resolve()
            inside = source_dir.resolve().is_relative_to(
                resolved_course
            ) and output.resolve().is_relative_to(resolved_course)
        except (OSError, RuntimeError) as exc:
            results.append(MergeOutcome(label, str(output), False, f"failed: {exc}"))
            continue
        if not inside:
            results.append(
                MergeOutcome(
                    label,
                    str(output),
                    False,
                    "failed: merge target escapes the configured course folder (symlink)",
                )
            )
            continue
        previous = state.generated(str(output))
        try:
            merged, sha, fingerprint = merge_pdfs(
                source_dir,
                output,
                previous_sha=previous[0] if previous else None,
                previous_fingerprint=previous[1] if previous else None,
                allow_icloud_download=force,
            )
        except Exception as exc:  # broken PDFs must not break the sync
            results.append(MergeOutcome(label, str(output), False, f"failed: {exc}"))
            continue
        if merged.written and sha and fingerprint:
            state.set_generated(str(output), sha, fingerprint)
        results.append(
            MergeOutcome(
                label,
                str(output),
                merged.written,
                merged.reason or f"{len(merged.inputs)} PDFs",
            )
        )
    return results
