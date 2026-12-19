"""Apply the current rules to files that were synced before (`studip reorganize`).

Only files tracked in the state are moved, only within their course folder,
never onto an existing file. Every move is journaled so `studip undo` can
revert the last reorganisation. Nothing is ever deleted.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from . import paths
from .config import Config
from .fsutil import (
    exclusive_lock,
    fsync_dir,
    local_stat,
    move_no_clobber,
    path_key,
    path_problem,
    sha256_file,
    with_suffix_number,
)
from .models import RemoteFile
from .planner import build_router
from .postprocess import extracted_instead
from .rename import RenameError
from .state import FileRecord, State
from .suggest import FOLDER_TYPES

log = logging.getLogger(__name__)
FOLDER_TYPE_CATEGORIES = frozenset(FOLDER_TYPES.values())


def _inside_dir(target: Path, base: Path) -> bool:
    try:
        return target.resolve().is_relative_to(base.resolve())
    except (OSError, RuntimeError):
        return False


@dataclass(frozen=True)
class Move:
    record: FileRecord
    src: Path
    dst: Path
    rule_id: str | None
    by_default: bool
    problem: str = ""  # non-empty: will not be moved
    course_dir: Path | None = None


def remote_from_record(record: FileRecord) -> RemoteFile:
    return RemoteFile(
        id=record.file_id,
        course_id=record.course_id,
        name=record.remote_name,
        folder_path=record.remote_folder_path,
        size=record.filesize,
        chdate=datetime.fromisoformat(record.chdate),
        mime_type=record.mime_type,
        description=record.description,
        downloadable=True,
        folder_type=record.folder_type,
    )


def plan_reorganize(cfg: Config, state: State, course_id: str | None = None) -> list[Move]:
    moves: list[Move] = []
    claimed: set[str] = set()
    for cid, course in cfg.courses.items():
        if course.exclude or (course_id and cid != course_id):
            continue
        route_file = build_router(cfg, course)
        course_dir = cfg.course_dir(course)
        # The semester is not stored per file: a rename template that uses {semester} keeps
        # the name the sync gave the file instead of renaming it to "_name.pdf".
        semester_rules = {r.id for r in course.rules if r.rename and "{semester" in r.rename}
        for record in sorted(state.for_course(cid).values(), key=lambda r: r.local_path):
            src = Path(record.local_path)
            if extracted_instead(src):
                continue  # only its extracted folder is left; that one is the user's
            try:
                route = route_file(remote_from_record(record))
            except RenameError as exc:
                moves.append(Move(record, src, src, None, False, str(exc), course_dir))
                continue
            if route.skip:
                continue
            if (
                not record.folder_type
                and (record.rule_id or "").startswith("auto:")
                and (record.rule_id or "")[5:] in FOLDER_TYPE_CATEGORIES
                and route.rule_id != record.rule_id
                and (route.by_default or (route.rule_id or "").startswith("auto:"))
            ):
                # Synced before the folder type was stored: it may have placed the
                # file (a homework folder), so automatic sorting alone never moves it.
                continue
            if route.rule_id in semester_rules:
                dst = course_dir / route.subdir / src.name  # already carries any "_v2"
            else:
                dst = course_dir / route.subdir / route.name
                if record.version > 1:
                    dst = with_suffix_number(dst, record.version, "_v{n}")
            if path_key(dst) == path_key(src):
                continue
            problem = ""
            if issue := path_problem(dst):
                problem = issue
            elif not _inside_dir(dst, course_dir):
                problem = "target escapes the configured course folder (symlink)"
            elif not src.exists():
                problem = "source missing (moved by hand?)"
            elif dst.exists() or path_key(dst) in claimed:
                problem = "target already exists"
            elif (
                not dst.parent.is_dir()
                and not cfg.create_missing_dirs
                and (
                    path_key(dst.parent) != path_key(course_dir / cfg.course_default_target(course))
                    or " / " in cfg.course_default_target(course)
                )
            ):
                problem = "target folder does not exist"
            if not problem:
                claimed.add(path_key(dst))
            moves.append(
                Move(record, src, dst, route.rule_id, route.by_default, problem, course_dir)
            )
    return moves


def pending_moves(cfg: Config, state: State) -> list[Move]:
    """Synced files that the current rules or automatic routing would put elsewhere.

    Only files whose routing changed since they were placed count: a file moved
    by hand while its rule stayed the same was the user's choice, not a hint.
    """
    try:
        moves = plan_reorganize(cfg, state)
    except (OSError, RuntimeError):
        return []
    return [
        m
        for m in moves
        if not m.problem
        and (m.rule_id != m.record.rule_id or m.by_default != m.record.routed_by_default)
    ]


def apply_reorganize(moves: list[Move], state: State) -> tuple[int, list[tuple[Move, str]]]:
    with exclusive_lock(paths.lock_file()):
        return _apply_reorganize(moves, state)


def _apply_reorganize(moves: list[Move], state: State) -> tuple[int, list[tuple[Move, str]]]:
    run_id = state.start_run("reorganize")
    done = 0
    failed: list[tuple[Move, str]] = []
    for move in moves:
        if move.problem:
            continue
        try:
            if move.course_dir is not None and not _inside_dir(move.dst, move.course_dir):
                raise OSError("Target escapes the configured course folder (symlink).")
            if not move.dst.parent.is_dir():
                move.dst.parent.mkdir(parents=True)
                state.journal(run_id, "mkdir", str(move.dst.parent))
            state.journal(run_id, "move-intent", str(move.dst), src=str(move.src))
            move_no_clobber(move.src, move.dst)
        except (OSError, RuntimeError) as exc:
            # Only mark aborted if no hardlink duplicate remains at dst.
            duplicate = move.src.exists() and move.dst.exists() and move.src.samefile(move.dst)
            if not duplicate:
                state.journal(run_id, "move-aborted", str(move.dst), src=str(move.src))
            failed.append((move, str(exc)))
            continue
        state.journal(run_id, "move", str(move.dst), src=str(move.src))
        state.upsert(
            replace(
                move.record,
                local_path=str(move.dst),
                rule_id=move.rule_id,
                routed_by_default=move.by_default,
            )
        )
        done += 1
        log.info("move %s -> %s", move.src, move.dst)
    state.finish_run(run_id, {"moved": done, "failed": len(failed)})
    return done, failed


@dataclass(frozen=True)
class UndoStep:
    op: str
    src: str | None
    dst: str
    problem: str = ""
    seq: int | None = None


def plan_undo(state: State) -> tuple[int | None, list[UndoStep]]:
    """Steps to revert the most recent reorganize run (newest first)."""
    runs = state.runs(100)
    undone = {
        summary.get("of_run")
        for r in runs
        if r["mode"] == "undo" and r["summary"]
        if (summary := json.loads(r["summary"])).get("complete", True)
    }
    run = None
    entries = []
    for candidate in runs:
        if candidate["mode"] != "reorganize" or candidate["run_id"] in undone:
            continue
        cand_entries = state.journal_entries(candidate["run_id"])
        if any(e["op"] in ("move", "move-intent", "mkdir") for e in cand_entries):
            run = candidate
            entries = cand_entries
            break
    if run is None:
        return None, []
    completed = {
        seq
        for r in runs
        if r["mode"] == "undo" and r["summary"]
        if (summary := json.loads(r["summary"])).get("of_run") == run["run_id"]
        for seq in summary.get("completed_steps", [])
    }
    steps = []
    completed_moves = {(e["src"], e["dst"]) for e in entries if e["op"] in ("move", "move-aborted")}
    records = {path_key(r.local_path): r for r in state.all()}
    for entry in reversed(entries):
        if entry["seq"] in completed:
            continue
        problem = ""
        if entry["op"] == "move-aborted":
            continue
        if entry["op"] == "move-intent":
            if (entry["src"], entry["dst"]) in completed_moves:
                continue
            src, dst = Path(entry["src"]), Path(entry["dst"])
            if not dst.exists():
                continue  # crash before publication: nothing to undo
            if src.exists():
                if src.samefile(dst):
                    steps.append(UndoStep("unlink-hardlink", str(src), str(dst), seq=entry["seq"]))
                continue  # an occupied original is never replaced
            record = records.get(path_key(src)) or records.get(path_key(dst))
            st_dst = local_stat(dst)
            if record is None or record.local_digest is None:
                problem = "unfinished move has no verifiable digest; inspect both paths"
            elif st_dst is None or st_dst.dataless:
                problem = "unfinished move target is only in iCloud; inspect both paths"
            elif sha256_file(dst) != record.local_digest:
                problem = "unfinished move target was modified; inspect both paths"
            steps.append(UndoStep("move", str(src), str(dst), problem, entry["seq"]))
            continue
        if entry["op"] not in ("move", "mkdir"):
            continue
        if entry["op"] == "move":
            if not Path(entry["dst"]).exists():
                problem = "file is no longer where reorganize put it"
            elif Path(entry["src"]).exists():
                problem = "original location is occupied again"
        steps.append(UndoStep(entry["op"], entry["src"], entry["dst"], problem, entry["seq"]))
    return run["run_id"], steps


def apply_undo(state: State, run_id: int, steps: list[UndoStep]) -> int:
    with exclusive_lock(paths.lock_file()):
        return _apply_undo(state, run_id, steps)


def _apply_undo(state: State, run_id: int, steps: list[UndoStep]) -> int:
    by_path = {path_key(r.local_path): r for r in state.all()}
    undone = 0
    undo_run = state.start_run("undo")
    completed: list[int] = []
    for step in steps:
        if step.problem:
            continue
        if step.op == "move" and step.src:
            move_no_clobber(Path(step.dst), Path(step.src))
            record = by_path.get(path_key(step.dst)) or by_path.get(path_key(step.src))
            if record:
                state.upsert(replace(record, local_path=step.src))
            state.journal(undo_run, "move", step.src, src=step.dst)
            undone += 1
        elif step.op == "unlink-hardlink" and step.src:
            source, destination = Path(step.src), Path(step.dst)
            if source.exists() and destination.exists() and source.samefile(destination):
                destination.unlink()
                fsync_dir(destination.parent)
                undone += 1
        elif step.op == "mkdir":
            directory = Path(step.dst)
            try:
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()  # only empty folders this tool created
            except OSError as exc:
                log.warning("could not remove empty folder %s: %s", directory, exc)
        if step.seq is not None:
            completed.append(step.seq)
            state.checkpoint_run(
                undo_run,
                {
                    "undone": undone,
                    "of_run": run_id,
                    "completed_steps": completed,
                    "complete": False,
                },
            )
    state.finish_run(
        undo_run,
        {
            "undone": undone,
            "of_run": run_id,
            "completed_steps": completed,
            "complete": len(completed) == len(steps),
        },
    )
    return undone
