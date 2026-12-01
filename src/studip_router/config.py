"""Load and validate the TOML configuration.

Errors carry the key path (``courses.<id>.target``) so users can find them;
TOML syntax errors additionally carry line and column from ``tomllib``.
"""

from __future__ import annotations

import math
import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .api import base_url_problem
from .rename import SPACES, UMLAUTS, RenameOptions
from .rules import Rule, parse_rules

ON_UPDATE = ("version", "overwrite", "skip")
ON_CONFLICT = ("suffix", "skip", "error")


class ConfigError(Exception):
    def __init__(self, path: Path, problems: list[str]) -> None:
        self.path = path
        self.problems = problems
        super().__init__(f"{path}:\n" + "\n".join(f"  - {p}" for p in problems))


@dataclass(frozen=True)
class ExcludeConfig:
    globs: tuple[str, ...] = ()
    mime: tuple[str, ...] = ()
    max_size_mb: float | None = None
    folders: tuple[str, ...] = ()  # globs on Stud.IP folder names, any level


# Subfolders of a new course folder: automatic routing finds them by name.
DEFAULT_COURSE_FOLDERS = ("Folien", "Übungen", "Klausur", "Sonstiges")

# Stud.IP creates these when Courseware is imported: page images, logos, "blob[12]".
DEFAULT_EXCLUDED_FOLDERS = ("CoursewareImport*",)
DEFAULT_EXCLUDE = ExcludeConfig(
    mime=("video/*",), max_size_mb=200, folders=DEFAULT_EXCLUDED_FOLDERS
)


@dataclass(frozen=True)
class CourseConfig:
    id: str
    name: str = ""
    target: str = ""
    exclude: bool = False
    default_target: str | None = None
    exclude_files: ExcludeConfig = ExcludeConfig()
    rules: tuple[Rule, ...] = ()
    rename: RenameOptions | None = None  # None: use the global options
    unzip: bool | None = None
    merge: MergeConfig | None = None
    courseware: bool | None = None


@dataclass(frozen=True)
class MergeConfig:
    """Merge all PDFs of ``source`` (relative to the course folder) into ``output``."""

    source: str
    output: str


@dataclass(frozen=True)
class Config:
    path: Path
    base_url: str
    username: str
    root: Path
    semester: str = "current"
    only_configured_courses: bool = True
    on_update: str = "version"
    on_conflict: str = "suffix"
    default_target: str = "Sonstiges"
    create_missing_dirs: bool = False
    exclude: ExcludeConfig = DEFAULT_EXCLUDE
    unzip: bool = False
    notify: bool = True
    follow_renames: bool = True
    courseware: bool = False  # also sync files from Courseware pages (more requests)
    watch_dates: bool = True  # report cancelled, moved and re-roomed course dates
    auto_route: bool = True  # no rule matches: use the Stud.IP folder name (Übung, Folien...)
    keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)  # your own, per category
    course_folders: tuple[str, ...] = DEFAULT_COURSE_FOLDERS  # subfolders of new course folders
    rename: RenameOptions = field(default_factory=RenameOptions)
    courses: dict[str, CourseConfig] = field(default_factory=dict)
    ui_theme: str = "tokyo-night"
    update_check: bool = False  # opt-in: ask PyPI once a week for a newer release

    def course_dir(self, course: CourseConfig) -> Path:
        target = Path(course.target).expanduser()
        return target if target.is_absolute() else self.root / target

    def course_rename(self, course: CourseConfig) -> RenameOptions:
        return course.rename or self.rename

    def course_courseware(self, course: CourseConfig) -> bool:
        return self.courseware if course.courseware is None else course.courseware

    def course_unzip(self, course: CourseConfig) -> bool:
        return self.unzip if course.unzip is None else course.unzip

    def course_default_target(self, course: CourseConfig) -> str:
        return course.default_target or self.default_target

    def shared_course_dirs(self) -> dict[Path, list[str]]:
        """Folders that more than one active course syncs into: their files would mix."""
        by_dir: dict[Path, list[str]] = {}
        for course in self.courses.values():
            if course.exclude or not course.target:
                continue
            by_dir.setdefault(self.course_dir(course), []).append(course.name or course.id)
        return {d: names for d, names in by_dir.items() if len(names) > 1}

    def course_exclude(self, course: CourseConfig) -> ExcludeConfig:
        """Global exclusions extended (and size limit overridden) by the course's own."""
        own = course.exclude_files
        return ExcludeConfig(
            globs=self.exclude.globs + own.globs,
            mime=self.exclude.mime + own.mime,
            max_size_mb=own.max_size_mb
            if own.max_size_mb is not None
            else self.exclude.max_size_mb,
            folders=self.exclude.folders + own.folders,
        )


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


# Places a sync must never write into directly (a typo like root = "/" or "~").
_SYSTEM_DIRS = (  # not /var, /private, /opt: temp folders and Homebrew live there
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/proc",
    "/sbin",
    "/sys",
    "/usr",
    "/System",
    "/Library",
    "/Applications",
    "/private/etc",  # macOS: /etc is a symlink to it
)


KEYWORD_CATEGORIES = ("exams", "solutions", "exercises", "slides", "reading")


def _keywords(v: Any, data: Any) -> dict[str, tuple[str, ...]]:
    """[sync.keywords]: exercises = ["Werkstatt"] - own words per category."""
    from .suggest import normalise_name

    if not isinstance(data, dict):
        v.problems.append("sync.keywords: expected a table")
        return {}
    result: dict[str, tuple[str, ...]] = {}
    for category, words in data.items():
        where = f"sync.keywords.{category}"
        if category not in KEYWORD_CATEGORIES:
            v.problems.append(f"{where}: unknown category, use {', '.join(KEYWORD_CATEGORIES)}")
            continue
        if not isinstance(words, list) or not all(isinstance(w, str) and w.strip() for w in words):
            v.problems.append(f"{where}: expected a list of words")
            continue
        # the same spelling the names get before matching: "Lab-Report" -> "lab report"
        cleaned: list[str] = []
        for w in words:
            norm = re.sub(r"[_\-.+]+", " ", normalise_name(w.strip())).strip()
            if not norm:
                v.problems.append(f"{where}: keyword {w!r} must contain letters or digits")
            else:
                cleaned.append(norm)
        if cleaned:
            result[category] = tuple(cleaned)
    return result


def unsafe_folder(value: str) -> str | None:
    """Why ``value`` must not be a sync root or course folder, or None if it is fine."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = path
    home = Path.home()
    if resolved == Path(resolved.anchor):
        return "must not be the file system root"
    if resolved in (home, home.resolve()):
        return "must not be your home folder itself; use a folder inside it"
    # Both spellings: symlinks differ per OS (on macOS /etc -> /private/etc).
    for candidate in (path, resolved):
        for system in _SYSTEM_DIRS:
            if candidate == Path(system) or Path(system) in candidate.parents:
                return f"must not be inside the system folder {system}"
    return None


class _Validator:
    def __init__(self) -> None:
        self.problems: list[str] = []

    def table(self, data: Any, where: str, allowed: set[str]) -> dict[str, Any]:
        if not isinstance(data, dict):
            self.problems.append(f"{where}: expected a table")
            return {}
        for key in data.keys() - allowed:
            hint = f" (allowed: {', '.join(sorted(allowed))})" if allowed else ""
            self.problems.append(f"{where}.{key}: unknown key{hint}")
        return data

    def get(
        self,
        data: dict,
        key: str,
        where: str,
        kind: type | tuple,
        default: Any = None,
        required: bool = False,
    ) -> Any:
        if key not in data:
            if required:
                self.problems.append(f"{where}.{key}: required")
            return default
        value = data[key]
        # bool is an int subclass; don't accept true for a number
        if not isinstance(value, kind) or (isinstance(value, bool) and bool not in _kinds(kind)):
            names = "/".join(k.__name__ for k in _kinds(kind))
            self.problems.append(f"{where}.{key}: expected {names}, got {type(value).__name__}")
            return default
        return value

    def choice(
        self, data: dict, key: str, where: str, options: tuple[str, ...], default: str
    ) -> str:
        value = self.get(data, key, where, str, default)
        if value not in options:
            self.problems.append(f"{where}.{key}: must be one of {', '.join(options)}")
            return default
        return value

    def str_list(self, data: dict, key: str, where: str) -> tuple[str, ...] | None:
        value = self.get(data, key, where, list)
        if value is None:
            return None
        if not all(isinstance(v, str) for v in value):
            self.problems.append(f"{where}.{key}: expected a list of strings")
            return None
        return tuple(value)

    def rel_path(self, value: str, where: str, allow_absolute: bool) -> str:
        value = nfc(value.strip())
        if not value:
            self.problems.append(f"{where}: must not be empty")
            return value
        p = PurePosixPath(value)
        if (p.is_absolute() or value.startswith("~")) and not allow_absolute:
            self.problems.append(f"{where}: must be relative to the course folder")
        if ".." in p.parts:
            self.problems.append(f"{where}: '..' is not allowed")
        return value

    def rename(self, data: Any, where: str, base: RenameOptions) -> RenameOptions:
        data = self.table(
            data,
            where,
            {"pad_numbers", "spaces", "umlauts", "lowercase", "strip_prefixes", "portable"},
        )
        values: dict[str, Any] = {}
        if "pad_numbers" in data:
            pad = self.get(data, "pad_numbers", where, int, base.pad_numbers)
            if not 0 <= pad <= 6:
                self.problems.append(f"{where}.pad_numbers: must be between 0 and 6")
            values["pad_numbers"] = pad
        if "spaces" in data:
            values["spaces"] = self.choice(data, "spaces", where, SPACES, base.spaces)
        if "umlauts" in data:
            values["umlauts"] = self.choice(data, "umlauts", where, UMLAUTS, base.umlauts)
        if "lowercase" in data:
            values["lowercase"] = self.get(data, "lowercase", where, bool, base.lowercase)
        if "portable" in data:
            values["portable"] = self.get(data, "portable", where, bool, base.portable)
        if "strip_prefixes" in data:
            values["strip_prefixes"] = self.str_list(data, "strip_prefixes", where) or ()
        return base.merged(values)

    def exclude(self, data: Any, where: str, base: ExcludeConfig) -> ExcludeConfig:
        data = self.table(data, where, {"globs", "mime", "max_size_mb", "folders"})
        size = self.get(data, "max_size_mb", where, (int, float), base.max_size_mb)
        if size is not None and (not math.isfinite(size) or size < 0):
            self.problems.append(
                f"{where}.max_size_mb: must be finite and 0 (no limit) or positive"
            )
        globs = self.str_list(data, "globs", where)
        mime = self.str_list(data, "mime", where)
        folders = self.str_list(data, "folders", where)
        return ExcludeConfig(
            globs=base.globs if globs is None else globs,
            mime=base.mime if mime is None else mime,
            max_size_mb=size,
            folders=base.folders if folders is None else folders,
        )


def _kinds(kind: type | tuple) -> tuple[type, ...]:
    return kind if isinstance(kind, tuple) else (kind,)


def load(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(
            path, ["file not found; run `studip init` or copy config.example.toml"]
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(path, [f"TOML syntax error: {exc}"]) from exc
    return parse(raw, path)


def parse(raw: dict[str, Any], path: Path) -> Config:
    v = _Validator()
    top = v.table(raw, "config", {"server", "sync", "rename", "courses", "ui"})
    ui = v.table(top.get("ui", {}), "ui", {"theme", "update_check"})

    server = v.table(top.get("server", {}), "server", {"base_url", "username"})
    base_url = v.get(server, "base_url", "server", str, "", required=True).strip()
    if not base_url:
        v.problems.append("server.base_url: enter your Stud.IP HTTPS address")
    if base_url and (problem := base_url_problem(base_url)):
        v.problems.append(f"server.base_url: {problem}")
    username = v.get(server, "username", "server", str, "", required=True).strip()
    if not username:
        v.problems.append("server.username: enter your Stud.IP username")

    sync = v.table(
        top.get("sync", {}),
        "sync",
        {
            "root",
            "semester",
            "only_configured_courses",
            "on_update",
            "on_conflict",
            "default_target",
            "create_missing_dirs",
            "exclude",
            "unzip",
            "notify",
            "follow_renames",
            "courseware",
            "watch_dates",
            "auto_route",
            "course_folders",
            "keywords",
        },
    )
    root = nfc(v.get(sync, "root", "sync", str, "", required=True).strip())
    root_path = Path(root).expanduser()
    if not root_path.is_absolute():
        root_path = path.expanduser().absolute().parent / root_path
    if root.strip() and (problem := unsafe_folder(str(root_path))):
        v.problems.append(f"sync.root: {problem}")
    elif "root" in sync and not root.strip():
        v.problems.append("sync.root: must not be empty")
    folders = v.str_list(sync, "course_folders", "sync")
    course_folders = tuple(
        v.rel_path(f, "sync.course_folders", False)
        for f in (DEFAULT_COURSE_FOLDERS if folders is None else folders)
    )
    default_target = v.rel_path(
        v.get(sync, "default_target", "sync", str, "Sonstiges"), "sync.default_target", False
    )
    global_exclude = v.exclude(sync.get("exclude", {}), "sync.exclude", DEFAULT_EXCLUDE)

    rename = v.rename(top.get("rename", {}), "rename", RenameOptions())

    courses: dict[str, CourseConfig] = {}
    raw_courses = top.get("courses", {})
    course_table = v.table(
        raw_courses, "courses", set(raw_courses) if isinstance(raw_courses, dict) else set()
    )
    for cid, course in course_table.items():
        where = f"courses.{cid}"
        course = v.table(
            course,
            where,
            {
                "name",
                "target",
                "exclude",
                "default_target",
                "exclude_files",
                "rules",
                "rename",
                "unzip",
                "merge",
                "courseware",
            },
        )
        excluded = v.get(course, "exclude", where, bool, False)
        target = v.get(course, "target", where, str, "", required=not excluded)
        if not excluded and "target" in course and not target.strip():
            v.problems.append(f"{where}.target: must not be empty")
        if target:
            target = v.rel_path(target, f"{where}.target", allow_absolute=True)
            # absolute targets (outside the root) are allowed, but never "/", "~" or /etc
            if problem := unsafe_folder(target):
                v.problems.append(f"{where}.target: {problem}")
        course_default = v.get(course, "default_target", where, str)
        if course_default is not None:
            course_default = v.rel_path(course_default, f"{where}.default_target", False)
        rules, rule_problems = parse_rules(course.get("rules", []), f"{where}.rules")
        v.problems.extend(rule_problems)
        merge = None
        if "merge" in course:
            m = v.table(course["merge"], f"{where}.merge", {"source", "output"})
            source = v.get(m, "source", f"{where}.merge", str, "", required=True)
            output = v.get(m, "output", f"{where}.merge", str, "", required=True)
            if "source" in m and isinstance(m["source"], str):
                source = v.rel_path(source, f"{where}.merge.source", False)
            if "output" in m and isinstance(m["output"], str):
                output = v.rel_path(output, f"{where}.merge.output", False)
                if "/" in output:
                    v.problems.append(f"{where}.merge.output: give a file name, not a folder path")
            if source and output:
                merge = MergeConfig(source, output)
        courses[cid] = CourseConfig(
            id=cid,
            name=v.get(course, "name", where, str, ""),
            target=target,
            exclude=excluded,
            default_target=course_default,
            exclude_files=v.exclude(
                course.get("exclude_files", {}), f"{where}.exclude_files", ExcludeConfig()
            ),
            rules=rules,
            rename=v.rename(course["rename"], f"{where}.rename", rename)
            if "rename" in course
            else None,
            unzip=v.get(course, "unzip", where, bool),
            courseware=v.get(course, "courseware", where, bool),
            merge=merge,
        )

    config = Config(
        path=path,
        base_url=base_url.rstrip("/"),
        username=username,
        root=root_path,
        semester=v.get(sync, "semester", "sync", str, "current"),
        only_configured_courses=v.get(sync, "only_configured_courses", "sync", bool, True),
        on_update=v.choice(sync, "on_update", "sync", ON_UPDATE, "version"),
        on_conflict=v.choice(sync, "on_conflict", "sync", ON_CONFLICT, "suffix"),
        default_target=default_target,
        create_missing_dirs=v.get(sync, "create_missing_dirs", "sync", bool, False),
        exclude=global_exclude,
        unzip=v.get(sync, "unzip", "sync", bool, False),
        notify=v.get(sync, "notify", "sync", bool, True),
        follow_renames=v.get(sync, "follow_renames", "sync", bool, True),
        courseware=v.get(sync, "courseware", "sync", bool, False),
        watch_dates=v.get(sync, "watch_dates", "sync", bool, True),
        auto_route=v.get(sync, "auto_route", "sync", bool, True),
        keywords=_keywords(v, sync.get("keywords", {})),
        course_folders=course_folders,
        rename=rename,
        courses=courses,
        ui_theme=v.get(ui, "theme", "ui", str, "tokyo-night"),
        update_check=v.get(ui, "update_check", "ui", bool, False),
    )
    if v.problems:
        raise ConfigError(path, v.problems)
    return config
