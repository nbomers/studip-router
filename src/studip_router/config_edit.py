"""Change single values in the user's config while keeping comments and layout.

Every write is validated before it replaces the file, goes through a temporary
file, and the first change of a session keeps a ``.bak`` copy.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.items import Table

from .config import Config, ConfigError, parse
from .config_io import config_locked, save_config

_backed_up: set[Path] = set()


def _load(path: Path) -> tomlkit.TOMLDocument:
    original = path.read_text(encoding="utf-8")
    doc = tomlkit.parse(original)
    doc.__dict__["_source_text"] = original
    return doc


def _save(path: Path, doc: tomlkit.TOMLDocument) -> Config:
    text = tomlkit.dumps(doc)
    config = parse(tomllib.loads(text), path)  # raises ConfigError, nothing written
    save_config(path, doc.__dict__["_source_text"], text, backup=path not in _backed_up)
    _backed_up.add(path)
    return config


def _table(doc: Any, keys: tuple[str, ...], path: Path) -> Any:
    node = doc
    walked: list[str] = []
    for key in keys:
        walked.append(key)
        if key not in node:
            node[key] = tomlkit.table()
        node = node[key]
        if not isinstance(node, (dict, Table)):
            raise ConfigError(path, [f"{'.'.join(walked)}: expected a table, not a single value"])
    return node


@config_locked
def set_value(path: Path, keys: tuple[str, ...], value: Any) -> Config:
    """Set ``keys`` (e.g. ("sync", "on_update")) to ``value``; None removes the key."""
    if not keys or any(not k for k in keys):
        raise ConfigError(path, ["invalid empty key"])
    doc = _load(path)
    table = _table(doc, keys[:-1], path)
    if value is None:
        if keys[-1] in table:
            del table[keys[-1]]
    else:
        table[keys[-1]] = value
    return _save(path, doc)


def get_value(path: Path, keys: tuple[str, ...], default: Any = None) -> Any:
    node: Any = _load(path)
    for key in keys:
        if not isinstance(node, (dict, Table)) or key not in node:
            return default
        node = node[key]
    return node.unwrap() if hasattr(node, "unwrap") else node


@config_locked
def set_course(path: Path, course_id: str, **fields: Any) -> Config:
    """Create or update ``[courses.<id>]``; a value of None removes that key."""
    doc = _load(path)
    courses = _table(doc, ("courses",), path)
    if course_id not in courses:
        courses[course_id] = tomlkit.table()
    course = courses[course_id]
    for key, value in fields.items():
        if value is None:
            if key in course:
                del course[key]
        else:
            course[key] = value
    return _save(path, doc)


@config_locked
def edit_courses(
    path: Path, *, root: str | None = None, courses: dict[str, dict[str, Any]]
) -> Config:
    """Several course changes (and optionally ``sync.root``) in one validated write.

    ``courses`` maps a course id to its fields; a value of None removes that key.
    """
    doc = _load(path)
    if root is not None:
        _table(doc, ("sync",), path)["root"] = root
    table = _table(doc, ("courses",), path)
    for course_id, fields in courses.items():
        if course_id not in table:
            table[course_id] = tomlkit.table()
        course = table[course_id]
        for key, value in fields.items():
            if value is None:
                if key in course:
                    del course[key]
            else:
                course[key] = value
    return _save(path, doc)


@config_locked
def remove_course(path: Path, course_id: str) -> Config:
    """Delete ``[courses.<id>]`` with its rules (a course that is gone from Stud.IP).

    The first change of a session leaves ``config.toml.bak`` next to the file.
    """
    doc = _load(path)
    courses = doc.get("courses")
    if courses is None or course_id not in courses:
        raise KeyError(course_id)
    del courses[course_id]
    return _save(path, doc)


@config_locked
def remove_rule(path: Path, course_id: str, rule_id: str) -> Config:
    """Delete a single rule (by ``id``) from ``[courses.<course_id>]``."""
    doc = _load(path)
    courses = doc.get("courses")
    if not isinstance(courses, (dict, Table)) or course_id not in courses:
        raise KeyError(course_id)
    course = courses[course_id]
    rules = course.get("rules")
    if not isinstance(rules, list):
        raise KeyError(rule_id)
    for idx, raw in enumerate(rules):
        if isinstance(raw, (dict, Table)):
            rid = raw.get("id", f"rule-{idx + 1}")
            if rid == rule_id:
                del rules[idx]
                if not rules:
                    del course["rules"]
                return _save(path, doc)
    raise KeyError(rule_id)


def open_in_editor(path: Path) -> str | None:
    """Open ``path`` in $VISUAL/$EDITOR (quoted arguments allowed), else nano or vi.

    Returns a problem description instead of raising when no editor can be started.
    """
    configured = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    try:
        command = shlex.split(configured) if configured else []
    except ValueError as exc:
        return f"cannot read $VISUAL/$EDITOR ({exc})"
    if not command:
        found = shutil.which("nano") or shutil.which("vi")
        if found is None:
            return "no editor found; set $EDITOR, e.g. export EDITOR=nano"
        command = [found]
    try:
        subprocess.run([*command, str(path)], check=False)
    except OSError as exc:
        return f"could not start {command[0]!r}: {exc.strerror or exc}"
    return None
