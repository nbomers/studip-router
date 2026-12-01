"""Regression tests for the collective audit fixes and beginner TUI UX improvements."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

import keyring.errors
import pytest
import respx
from fake_studip import API, BASE, COURSE, install
from typer.testing import CliRunner

from studip_router import (
    auth,
    config,
    config_edit,
    dates,
    doctor,
    fsutil,
    news,
    paths,
    postprocess,
    rename,
    reorganize,
    rules,
    schedule,
    semester,
    suggest,
    sync,
    tomlwrite,
    wizard,
)
from studip_router.api import ApiError, StudipClient
from studip_router.cli import app, hoist_global_options
from studip_router.models import CourseDate, RemoteFile, Semester
from studip_router.planner import Kind, plan_course
from studip_router.state import FileRecord, State, StateError

# -- Backend & Sync -------------------------------------------------------------


@respx.mock
def test_fetch_news_without_published_does_not_crash_in_utc_plus(monkeypatch) -> None:
    if hasattr(time, "tzset"):
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
    try:
        respx.get(f"{API}/courses/{COURSE}/news").respond(
            200,
            json={
                "data": [
                    {
                        "id": "n1",
                        "attributes": {
                            "title": "No date",
                            "content": "Hello",
                            "publication-start": None,
                        },
                    },
                    {
                        "id": "n2",
                        "attributes": {
                            "title": "Dated",
                            "content": "World",
                            "publication-start": "2026-10-01T10:00:00+02:00",
                        },
                    },
                ]
            },
        )
        with StudipClient(BASE, "u", "p") as client:
            items = news.fetch_news(client, COURSE, "Course")
        assert [n.id for n in items] == ["n2", "n1"]
    finally:
        if hasattr(time, "tzset"):
            monkeypatch.delenv("TZ", raising=False)
            time.tzset()


def test_state_locked_db_reports_busy_not_damaged(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "state.sqlite"
    with State(db):
        pass

    class LockedConn:
        row_factory = None

        def execute(self, sql: str, *args):
            if "user_version" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self

        def close(self) -> None:
            pass

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: LockedConn())
    with pytest.raises(StateError, match=r"locked|busy|in use") as exc_info:
        State(db)
    assert "damaged" not in str(exc_info.value).lower()


def test_auth_session_password_cleared_on_set_and_delete(monkeypatch) -> None:
    monkeypatch.delenv("STUDIP_ROUTER_PASSWORD", raising=False)
    stored: dict[tuple[str, str], str] = {}

    class MemBackend:
        def get_password(self, service: str, account: str) -> str | None:
            return stored.get((service, account))

        def set_password(self, service: str, account: str, password: str) -> None:
            stored[(service, account)] = password

        def delete_password(self, service: str, account: str) -> None:
            if (service, account) not in stored:
                raise keyring.errors.PasswordDeleteError("missing")
            del stored[(service, account)]

    monkeypatch.setattr(auth, "_os_keyring", lambda: MemBackend())
    auth.remember_for_session(BASE, "u", "old-session")
    auth.set_password(BASE, "u", "new-keychain")
    assert auth.get_password(BASE, "u") == "new-keychain"
    assert auth.delete_password(BASE, "u") is True

    # Session-only password without keychain entry still deletes cleanly
    auth.remember_for_session(BASE, "u", "session-only")
    assert auth.delete_password(BASE, "u") is True
    with pytest.raises(auth.AuthError):
        auth.get_password(BASE, "u")


def test_upcoming_exams_sorted_and_filtered(tmp_path: Path) -> None:
    now = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
    with State(tmp_path / "state.sqlite") as state:
        state.replace_course_dates(
            "c1",
            [
                CourseDate(
                    id="e2",
                    course_id="c1",
                    course="C1",
                    start=now + timedelta(days=20),
                    end=now + timedelta(days=20, hours=2),
                    category="Klausur",
                    location="HS 2",
                    cancelled=False,
                    description="Final B",
                ),
                CourseDate(
                    id="e1",
                    course_id="c1",
                    course="C1",
                    start=now + timedelta(days=5),
                    end=now + timedelta(days=5, hours=2),
                    category="Klausur",
                    location="HS 1",
                    cancelled=False,
                    description="Final A",
                ),
            ],
        )
        state.replace_course_dates(
            "c2",
            [
                CourseDate(
                    id="e3",
                    course_id="c2",
                    course="C2",
                    start=now + timedelta(days=2),
                    end=now + timedelta(days=2, hours=2),
                    category="Klausur",
                    location="HS 3",
                    cancelled=False,
                    description="Excluded",
                ),
            ],
        )
        exams = dates.upcoming_exams(state, now, course_ids={"c1"})
    assert [e.id for e in exams] == ["e1", "e2"]


def test_fsutil_sanitize_and_truncate() -> None:
    assert fsutil.sanitize_filename(". .hidden.pdf") == "hidden.pdf"
    truncated = fsutil.truncate_name("verylongname", ".superlongextension", limit=10)
    assert len(truncated.encode()) <= 25  # clamps budget safely to 0 without negative slicing


def test_postprocess_windows_zip_dir_and_icloud_merge_inputs(tmp_path: Path) -> None:
    archive = tmp_path / "win.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("subdir\\", b"")
        zf.writestr("subdir\\notes.txt", b"hello")
    out = postprocess.extract_zip(archive)
    assert (out / "subdir" / "notes.txt").read_bytes() == b"hello"

    slides = tmp_path / "Folien"
    slides.mkdir()
    (slides / "01.pdf").write_bytes(b"%PDF-1.4")
    (slides / ".02.pdf.icloud").write_bytes(b"placeholder")
    inputs = postprocess.merge_inputs(slides, "All slides.pdf")
    assert [p.name for p in inputs] == ["01.pdf", "02.pdf"]
    fp = postprocess.inputs_fingerprint(inputs)
    assert isinstance(fp, str) and len(fp) == 64


@respx.mock
def test_api_courseware_pagination_and_transient_error() -> None:
    import httpx

    pages = [
        httpx.Response(
            200,
            json={
                "data": [
                    {"id": "u1", "relationships": {"structural-element": {"data": {"id": "e1"}}}}
                ],
                "meta": {"page": {"total": "2"}},  # string total also tested here
            },
        ),
        httpx.Response(
            200,
            json={
                "data": [
                    {"id": "u2", "relationships": {"structural-element": {"data": {"id": "e2"}}}}
                ],
                "meta": {"page": {"total": "2"}},
            },
        ),
    ]
    respx.get(f"{API}/courses/{COURSE}/courseware-units").mock(side_effect=pages)
    respx.get(f"{API}/courseware-structural-elements/e1").respond(
        200,
        json={"data": {"id": "e1", "attributes": {"title": "Unit 1"}}, "included": []},
    )
    respx.get(f"{API}/courseware-structural-elements/e1/descendants").respond(
        200,
        json={"data": [], "included": []},
    )
    respx.get(f"{API}/courseware-structural-elements/e2").respond(500)
    with StudipClient(BASE, "u", "p", max_retries=0) as client, pytest.raises(ApiError):
        client.courseware_files(COURSE)


def test_sync_upcoming_semester_and_select_course(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    past = Semester("s0", "Past", now - timedelta(days=200), now - timedelta(days=50))
    current = Semester("s1", "Current", now - timedelta(days=40), now + timedelta(days=40))
    soon = Semester("s2", "Next", now + timedelta(days=5), now + timedelta(days=180))

    class FakeClient:
        def __init__(self, sems: list[Semester]) -> None:
            self._sems = sems

        def semesters(self) -> list[Semester]:
            return self._sems

    assert sync.upcoming_semester(FakeClient([past, current]), current) is None  # type: ignore[arg-type]
    assert sync.upcoming_semester(FakeClient([past, current, soon]), current) == soon  # type: ignore[arg-type]

    cfg = config.parse(
        {
            "server": {"base_url": BASE, "username": "u"},
            "sync": {"root": str(tmp_path)},
            "courses": {
                COURSE: {"target": "Active", "name": "Active"},
                "excluded1": {"target": "Old", "name": "Old", "exclude": True},
            },
        },
        tmp_path / "config.toml",
    )
    from studip_router.models import Course

    entries = [
        sync.CourseEntry(Course(COURSE, "Active", None, None), cfg.courses[COURSE]),
        sync.CourseEntry(Course("excluded1", "Old", None, None), cfg.courses["excluded1"]),
        sync.CourseEntry(Course("unconf1", "New", None, None), None),
    ]
    with pytest.raises(ApiError, match="no active course"):
        sync.select_course(entries, "excluded1", include_unconfigured=False)
    with pytest.raises(ApiError, match="no active course"):
        sync.select_course(entries, "unconf1", include_unconfigured=False)
    assert sync.select_course(entries, "unconf1", include_unconfigured=True).course.id == "unconf1"


def test_planner_skip_rule_prevents_move_and_adoption_preserves_version(tmp_path: Path) -> None:
    import os

    course_dir = tmp_path / "Course"
    (course_dir / "Folien").mkdir(parents=True)
    cfg = config.parse(
        {
            "server": {"base_url": BASE, "username": "u"},
            "sync": {"root": str(tmp_path), "follow_renames": True},
            "courses": {
                COURSE: {
                    "target": "Course",
                    "rules": [{"id": "skip-tmp", "match": {"name_glob": "*.tmp"}, "skip": True}],
                }
            },
        },
        tmp_path / "config.toml",
    )
    course = cfg.courses[COURSE]
    existing_file = course_dir / "Folien" / "notes.pdf"
    existing_file.write_bytes(b"abc")
    st = existing_file.stat()
    record = FileRecord(
        file_id="f1",
        course_id=COURSE,
        remote_name="notes.pdf",
        remote_folder_path="Folien",
        chdate="2026-10-01T10:00:00+00:00",
        filesize=3,
        local_path=str(existing_file),
        local_size=3,
        local_mtime=st.st_mtime,
        sha256=fsutil.sha256_file(existing_file),
        version=1,
        synced_at="2026-10-01T10:00:00+00:00",
    )
    renamed_to_skip = RemoteFile(
        id="f1",
        course_id=COURSE,
        name="notes.tmp",
        folder_path="Folien",
        size=3,
        chdate=datetime(2026, 10, 1, 10, 0, tzinfo=UTC),
        mime_type="application/octet-stream",
        description="",
        downloadable=True,
    )
    plan = plan_course(cfg, course, [renamed_to_skip], {"f1": record})
    assert all(a.kind is not Kind.MOVE for a in plan.actions)

    # Adoption by_base preserves _v2 version number when a version chain exists on disk
    v2_dt = datetime(2026, 10, 2, 10, 0, tzinfo=UTC)
    (course_dir / "Folien" / "lecture.pdf").write_bytes(b"old")
    v2_path = course_dir / "Folien" / "lecture_v2.pdf"
    v2_path.write_bytes(b"hello")
    os.utime(v2_path, (v2_dt.timestamp(), v2_dt.timestamp()))
    v2_remote = RemoteFile(
        id="f2",
        course_id=COURSE,
        name="lecture.pdf",
        folder_path="Folien",
        size=5,
        chdate=v2_dt,
        mime_type="application/pdf",
        description="",
        downloadable=True,
    )
    plan2 = plan_course(cfg, course, [v2_remote], {})
    assert plan2.actions[0].kind is Kind.ADOPT and plan2.actions[0].version == 2


def test_reorganize_undo_non_empty_mkdir_completes(tmp_path: Path) -> None:
    with State(tmp_path / "state.sqlite") as state:
        extra_dir = tmp_path / "created_dir"
        extra_dir.mkdir()
        (extra_dir / "user_note.txt").write_text("keep")
        run = state.start_run("reorganize")
        state.journal(run, "mkdir", str(extra_dir))
        state.finish_run(run, {"moved": 0})
        run_id, steps = reorganize.plan_undo(state)
        assert run_id == run and len(steps) == 1
        assert reorganize.apply_undo(state, run_id, steps) == 0
        # Undo queue must not wedge on the non-empty folder
        assert reorganize.plan_undo(state) == (None, [])
        assert (extra_dir / "user_note.txt").exists()


# -- Config, Rules, Rename, Suggest, TOML, Wizard, Schedule, Doctor -------------


def test_config_rejects_blank_keywords_and_bad_merge(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError):
        config.parse(
            {
                "server": {"base_url": BASE, "username": "u"},
                "sync": {"root": str(tmp_path), "keywords": {"slides": ["---"]}},
            },
            tmp_path / "config.toml",
        )
    with pytest.raises(config.ConfigError):
        config.parse(
            {
                "server": {"base_url": BASE, "username": "u"},
                "sync": {"root": str(tmp_path)},
                "courses": {
                    COURSE: {"target": "C", "merge": {"source": "Folien", "output": "a/b.pdf"}}
                },
            },
            tmp_path / "config.toml",
        )


def test_rules_group_zero_and_rename_edge_cases() -> None:
    _, problems = rules.parse_rules(
        [{"id": "r1", "match": {"name_glob": "*.pdf"}, "target": "Folien", "rename": "{0}"}],
        "test",
    )
    assert problems and "0" in problems[0]
    parsed, problems2 = rules.parse_rules(
        [{"id": "r1", "match": {"name_regex": r"(\d+)"}, "target": "Folien", "rename": "{0}"}],
        "test",
    )
    assert not problems2 and len(parsed) == 1

    # German ß <-> ss length change in strip_prefix (exact 13-char boundary, not 12)
    opts = rename.RenameOptions(strip_prefixes=("Übungsstraße_",))
    assert rename.normalise("Übungsstrasse_01.pdf", opts) == "01.pdf"

    # Optional unmatched capture group with int format spec and :s on digit
    rule = rules.parse_rules(
        [
            {
                "id": "opt",
                "match": {"name_regex": r"sheet(?P<num>\d+)(?:_(?P<part>\d+))?"},
                "target": "T",
                "rename": "S{num:s}{part:02d}{ext}",
            }
        ],
        "test",
    )[0][0]
    f2 = RemoteFile(
        id="2",
        course_id=COURSE,
        name="sheet07.pdf",
        folder_path="",
        size=10,
        chdate=datetime(2026, 10, 1, tzinfo=UTC),
        mime_type="application/pdf",
        description="",
        downloadable=True,
    )
    assert rule.match.name_regex is not None
    m = rule.match.name_regex.search(f2.name)
    assert m is not None
    variables = rename.template_variables(f2, "Course", "WiSe", m)
    assert rename.render(rule.rename or "", variables) == "S07.pdf"


def test_suggest_glob_escape_and_tomlwrite_control_chars() -> None:
    assert suggest.folder_pattern("Folien [2026]") == "Folien [[]2026]*"
    assert "\\r" in tomlwrite.value("a\rb")
    block = tomlwrite.rule_block(
        COURSE,
        {"id": "r1", "match": {"name_glob": "*.pdf"}, "target": "Folien"},
        "line1\ninjected = true",
    )
    assert "\ninjected = true" not in block


def test_config_edit_non_table_and_remove_rule(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"[server]\nbase_url = '{BASE}'\nusername = 'u'\n"
        f"[sync]\nroot = '{tmp_path}'\n"
        f"[courses.{COURSE}]\ntarget = 'Course'\n"
        f"[[courses.{COURSE}.rules]]\nid = 'r1'\ntarget = 'Folien'\n"
        f"[courses.{COURSE}.rules.match]\nname_glob = '*.pdf'\n",
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError):
        config_edit.set_value(cfg_path, ("sync", "root", "nested"), "x")
    updated = config_edit.remove_rule(cfg_path, COURSE, "r1")
    assert updated.courses[COURSE].rules == ()


def test_wizard_semester_paths_schedule_and_doctor(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    icloud.mkdir(parents=True)
    assert wizard.display_path(icloud, home) == "iCloud Drive"
    assert wizard.display_path(home, home) == "~"
    assert wizard.unique_course_folder_names(["Analysis", "Analysis"]) == [
        "Analysis",
        "Analysis (2)",
    ]

    monkeypatch.setattr(Path, "home", lambda: home)
    cfg = config.parse(
        {"server": {"base_url": BASE, "username": "u"}, "sync": {"root": str(home / "Uni")}},
        tmp_path / "config.toml",
    )
    assert semester.typed_root(cfg, "iCloud Drive/Uni") == (icloud / "Uni").resolve()

    with pytest.raises(ValueError, match="reserved"):
        paths.set_profile("default")

    timer = tmp_path / "studip.timer"
    timer.write_text("OnUnitActiveSec=2h\n", encoding="utf-8")
    assert schedule._parse_timer_minutes(timer) == 120
    timer.write_text("OnUnitActiveSec=45min\n", encoding="utf-8")
    assert schedule._parse_timer_minutes(timer) == 45
    timer.write_text("OnUnitActiveSec=1d\n", encoding="utf-8")
    assert schedule._parse_timer_minutes(timer) == 1440

    with respx.mock:
        respx.get(f"{BASE}/jsonapi.php/v1/discovery").respond(401)
        checks = list(doctor._check_server(cfg))
        assert checks and checks[0].name == "server" and checks[0].level == "ok"


# -- CLI ------------------------------------------------------------------------


def test_cli_hoist_status_json_config_set_and_rules_test(tmp_path: Path, monkeypatch) -> None:
    assert hoist_global_options(["sync", "-pwork", "--json"]) == ["-pwork", "--json", "sync"]

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"[server]\nbase_url = '{BASE}'\nusername = 'u'\n"
        f"[sync]\nroot = '{tmp_path}'\n"
        f"[sync.exclude]\nmime = ['video/*']\nmax_size_mb = 50\n"
        f"[courses.{COURSE}]\ntarget = 'Course'\nname = 'Physics'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STUDIP_ROUTER_CONFIG", str(cfg_path))
    monkeypatch.setenv("STUDIP_ROUTER_STATE", str(tmp_path / "state.sqlite"))
    monkeypatch.delenv("STUDIP_ROUTER_PASSWORD", raising=False)
    monkeypatch.setattr(auth, "get_password", lambda *a, **kw: None)
    runner = CliRunner()

    res = runner.invoke(app, ["--json", "status"])
    assert res.exit_code == 0
    parsed = json.loads(res.stdout)  # single valid JSON object, never double JSON or TypeError
    assert "not logged in" in parsed["remote_error"]

    bad = runner.invoke(app, ["config", "set", "sync.root.bad", "x"])
    assert bad.exit_code == 2

    excluded = runner.invoke(app, ["rules", "test", "Physics", "lecture.mp4"])
    assert excluded.exit_code == 0 and "Excluded" in excluded.stdout


# -- TUI & Beginner UX ----------------------------------------------------------


async def _wait(pilot, cond, limit: int = 80) -> None:
    for _ in range(limit):
        if cond():
            return
        await pilot.pause(0.05)
    raise AssertionError("condition not reached")


@pytest.fixture
def tui_env(tmp_path: Path, monkeypatch):
    root = tmp_path / "uni"
    course_dir = root / "Quantum Cooking"
    (course_dir / "Folien").mkdir(parents=True)
    (course_dir / "Sonstiges").mkdir(parents=True)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"[server]\nbase_url = '{BASE}'\nusername = 'jdoe'\n"
        f"[sync]\nroot = '{root}'\n"
        f"[sync.exclude]\nmime = ['video/*']\n"
        f"[courses.{COURSE}]\ntarget = 'Quantum Cooking'\nname = 'Quantum Cooking'\n"
        f"[[courses.{COURSE}.rules]]\nid = 'custom-slides'\ntarget = 'Folien'\n"
        f"[courses.{COURSE}.rules.match]\nname_glob = '*slides*'\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "state.sqlite"
    monkeypatch.setenv("STUDIP_ROUTER_CONFIG", str(cfg_path))
    monkeypatch.setenv("STUDIP_ROUTER_PASSWORD", "pw")
    monkeypatch.setattr(paths, "state_db", lambda: db_path)
    monkeypatch.setattr(paths, "auth_pause_file", lambda: tmp_path / "auth.pause")
    monkeypatch.setattr("studip_router.new_version.check", lambda *a, **kw: None)
    return cfg_path, root, db_path


@respx.mock
async def test_tui_beginner_ux_improvements(tui_env) -> None:
    from textual.widgets import Button, DataTable, Input, Static, TabbedContent

    from studip_router.tui.app import HomeScreen, StudipRouterApp
    from studip_router.tui.settings import SettingRow, SettingsScreen
    from studip_router.tui.views import HistoryView, RulesView, SyncView
    from studip_router.tui.widgets import ConfirmScreen, DetailScreen

    cfg_path, root, db_path = tui_env
    install(respx.mock)

    # Seed duplicate local_path records in HistoryView to verify no DuplicateKey crash
    with State(db_path) as state:
        now_iso = datetime.now(UTC).isoformat()
        for fid in ("dup1", "dup2"):
            state.upsert(
                FileRecord(
                    file_id=fid,
                    course_id=COURSE,
                    remote_name="same.pdf",
                    remote_folder_path="Folien",
                    chdate=now_iso,
                    filesize=10,
                    local_path=str(root / "Quantum Cooking" / "Folien" / "same.pdf"),
                    local_size=10,
                    local_mtime=0.0,
                    sha256="a" * 64,
                    version=1,
                    synced_at=now_iso,
                )
            )

    app = StudipRouterApp()
    async with app.run_test(size=(80, 24)) as pilot:
        # 1. HomeScreen keeps #next visible at 80x24
        await _wait(pilot, lambda: isinstance(app.screen, HomeScreen))
        assert app.screen.query_one("#next").display is True

        # 2. ConfirmScreen(default=False) marks No as primary
        await app.push_screen(ConfirmScreen("Dangerous?", default=False))
        await pilot.pause()
        assert app.screen.query_one("#no", Button).variant == "primary"
        assert app.screen.query_one("#yes", Button).variant == "default"
        await pilot.press("escape")
        await _wait(pilot, lambda: isinstance(app.screen, HomeScreen))

        # 3. HistoryView renders duplicate local_path records without crashing
        await pilot.press("w")
        await _wait(pilot, lambda: isinstance(app.screen, HistoryView))
        assert app.screen.query_one(DataTable).row_count == 2
        await pilot.press("escape")
        await _wait(pilot, lambda: isinstance(app.screen, HomeScreen))

        # 4. SyncView: Enter on preview row opens Details (not sync!), Esc clears filter
        await pilot.press("p")
        await _wait(pilot, lambda: isinstance(app.screen, SyncView) and app.screen.plan is not None)
        view = app.screen
        await pilot.press("enter")
        await _wait(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("escape")
        await _wait(pilot, lambda: isinstance(app.screen, SyncView))
        await pilot.press("slash")
        field = view.query_one("#plan-filter", Input)
        field.value = "Orga"
        await pilot.pause()
        assert view.query_one(DataTable).row_count == 1
        await pilot.press("escape")
        await pilot.pause()
        assert field.value == "" and not field.display
        assert view.query_one(DataTable).row_count == 3
        await pilot.press("escape")
        await _wait(pilot, lambda: isinstance(app.screen, HomeScreen))

        # 5. RulesView: test-result catches exclusions and Tab 3 deletes rule
        await pilot.press("r")
        await _wait(pilot, lambda: isinstance(app.screen, RulesView))
        rules_view = app.screen
        tabs = rules_view.query_one("#rule-tabs", TabbedContent)
        tabs.active = "tab-test"
        await pilot.pause()
        rules_view.query_one("#test-course", Input).value = "Quantum"
        rules_view.query_one("#test-name", Input).value = "clip.mp4"
        await pilot.pause()
        assert "Not downloaded" in str(rules_view.query_one("#test-result", Static).render())
        tabs.active = "tab-list"
        await pilot.pause()
        assert rules_view.query_one("#rules-table", DataTable).row_count == 1
        await pilot.click("#btn-delete-rule")
        await _wait(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await _wait(pilot, lambda: not config.load(cfg_path).courses[COURSE].rules)
        assert rules_view.query_one("#rules-table", DataTable).row_count == 0
        await pilot.press("escape")
        await _wait(pilot, lambda: isinstance(app.screen, HomeScreen))

        # 6. SettingsScreen: click option accurately with padding
        await pilot.press("comma")
        await _wait(pilot, lambda: isinstance(app.screen, SettingsScreen))
        row = next(r for r in app.screen.query(SettingRow) if r.setting.label == "skip videos")
        row.focus()
        await pilot.pause()
        off_span = next((s, e) for s, e, v in row._spans if v is False)
        click_x = (off_span[0] + off_span[1]) // 2 + row.content_offset.x
        await pilot.click(row, offset=(click_x, 0))
        await pilot.pause()
        assert config.load(cfg_path).exclude.mime == ()
        await pilot.press("escape")

        # 7. Pressing 's' directly shows concrete filenames & target folders in Sync now? dialog
        await _wait(pilot, lambda: isinstance(app.screen, HomeScreen))
        await pilot.press("s")
        await _wait(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "Orga.pdf" in app.screen.detail
        assert "Sonstiges/" in app.screen.detail
        await pilot.press("n")
        await _wait(pilot, lambda: isinstance(app.screen, SyncView))
        await pilot.press("escape")


async def test_setup_screen_help_and_back_button(tmp_path: Path, monkeypatch) -> None:
    from studip_router.tui.app import StudipRouterApp
    from studip_router.tui.setup import SetupScreen
    from studip_router.tui.widgets import HelpScreen

    monkeypatch.setenv("STUDIP_ROUTER_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("STUDIP_ROUTER_STATE", str(tmp_path / "state.sqlite"))
    monkeypatch.setattr("studip_router.new_version.check", lambda *a, **kw: None)
    app = StudipRouterApp()
    async with app.run_test(size=(100, 30)) as pilot:
        assert isinstance(app.screen, SetupScreen)
        s = app.screen
        await pilot.press("f1")
        await _wait(pilot, lambda: isinstance(app.screen, HelpScreen))
        await pilot.press("escape")
        await _wait(pilot, lambda: isinstance(app.screen, SetupScreen))
        s.query_one("#step1").display = False
        s.query_one("#step2").display = True
        await pilot.pause()
        await pilot.click("#back2")
        await pilot.pause()
        assert s.query_one("#step1").display and not s.query_one("#step2").display
