"""Regressions for the screen review of November 2026 (setup, course folders, URLs)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import respx
from fake_studip import BASE, COURSE, OTHER, install
from test_tui import course_dir, wait_for  # noqa: F401  (fixture)

from studip_router import auth, instances, paths
from studip_router.api import base_url_problem, normalize_base_url
from studip_router.config import parse
from studip_router.doctor import Level, run_checks
from studip_router.models import Course, Semester
from studip_router.tui import ChoiceScreen, ConfirmScreen, StudipRouterApp
from studip_router.tui.views import NEW_FOLDER, CoursesView
from studip_router.wizard import course_folder_name, newest_semester_course, offered_courses

# -- #3 pasted browser addresses ------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "base"),
    [
        ("studip.example.edu", "https://studip.example.edu"),
        ("https://studip.example.edu/", "https://studip.example.edu"),
        ("https://studip.example.edu/dispatch.php/start?cid=1#x", "https://studip.example.edu"),
        ("https://x.example.edu/studip/dispatch.php/course/files", "https://x.example.edu/studip"),
        ("https://x.example.edu/studip/index.php", "https://x.example.edu/studip"),
        ("https://x.example.edu/jsonapi.php/v1/users/me", "https://x.example.edu"),
        ("http://localhost:8080/public/index.php", "http://localhost:8080"),
    ],
)
def test_pasted_addresses_become_the_base(typed: str, base: str) -> None:
    assert normalize_base_url(typed) == base
    assert base_url_problem(normalize_base_url(typed)) is None


@respx.mock
def test_404_without_a_studip_blames_the_address_not_the_api() -> None:
    import httpx

    from studip_router.tui.setup import _diagnose

    respx.get(f"{BASE}/jsonapi.php/v1/discovery").mock(return_value=httpx.Response(404))
    respx.get(f"{BASE}/index.php").mock(return_value=httpx.Response(404))
    hint = _diagnose(BASE)
    assert "No Stud.IP answers" in hint and "JSON:API" not in hint


# -- #5 known installations -----------------------------------------------------------


def test_university_search_finds_by_name_city_and_abbreviation() -> None:
    assert instances.search("osnabrueck")[0][1] == "https://studip.uni-osnabrueck.de"
    assert instances.search("Göttingen")[0][0].startswith("Georg-August")
    assert instances.search("tu")[0][0].startswith("Technische")  # word start first
    assert instances.search("") == [] and instances.search("nowhere u") == []
    for name, url, _ in instances.INSTANCES:
        assert base_url_problem(url) is None, name
        assert normalize_base_url(url) == url, name  # already a clean base address


# -- #7 short folder names --------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "folder"),
    [
        ("Introduction to Quantum Cooking", "Quantum Cooking"),
        ("Einführung in die Programmierung für Informatiker:innen (V+Ü)", "Programmierung"),
        ("Vorlesung: Lineare Algebra II", "Lineare Algebra II"),
        ("Analysis I (V)", "Analysis I"),
        ("Seminar zu Theoretischer Informatik", "Seminar zu Theoretischer Informatik"),
        ("IT", "IT"),
    ],
)
def test_course_folder_names_are_short(title: str, folder: str) -> None:
    assert course_folder_name(title) == folder


def test_long_course_folder_names_are_cut_at_a_word() -> None:
    name = course_folder_name(
        "Mathematische Methoden der Physik und deren Anwendungen in der Chemie und Biologie"
    )
    assert name == "Mathematische Methoden der Physik"


# -- #2 setup in the semester break -------------------------------------------------------


def _sem(sid: str, start: datetime, days: int) -> Semester:
    return Semester(id=sid, title=sid, start=start, end=start + timedelta(days=days))


@dataclass
class _Client:
    sems: list[Semester]
    course_list: list[Course]

    def semesters(self) -> list[Semester]:
        return self.sems

    def current_semester(self) -> Semester:
        now = datetime.now().astimezone()
        return next(s for s in self.sems if s.start <= now <= s.end)

    def courses(self, _user: str) -> list[Course]:
        return self.course_list


def test_setup_before_a_semester_offers_its_courses() -> None:
    now = datetime.now().astimezone()
    summer = _sem("SoSe", now - timedelta(days=160), 180)
    winter = _sem("WiSe", summer.end + timedelta(seconds=1), 180)
    later = _sem("Later", winter.end + timedelta(seconds=1), 180)
    client = _Client(
        [summer, winter, later],
        [
            Course("a", "Old seminar", summer, summer),
            Course("b", "Winter lecture", winter, winter),
            Course("c", "Study group", None, None),
            Course("d", "Far future", later, later),
        ],
    )
    courses, current, upcoming = offered_courses(client, "u")
    assert (current.title, upcoming and upcoming.title) == ("SoSe", "WiSe")
    assert [c.id for c in courses] == ["a", "c", "b"]  # sorted by title
    newest = {c.id: newest_semester_course(c, current, upcoming) for c in courses}
    assert newest == {"a": False, "b": True, "c": True}


def test_setup_mid_semester_offers_only_the_current_one() -> None:
    now = datetime.now().astimezone()
    current = _sem("Now", now - timedelta(days=30), 180)
    nxt = _sem("Next", current.end + timedelta(seconds=1), 180)  # 150 days away
    client = _Client([current, nxt], [Course("b", "Next lecture", nxt, nxt)])
    courses, _, upcoming = offered_courses(client, "u")
    assert upcoming is None and courses == []


# -- #1 two courses, one folder -----------------------------------------------------------


def test_config_and_doctor_report_a_shared_course_folder(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "uni"
    (root / "Shared").mkdir(parents=True)
    cfg = parse(
        {
            "server": {"base_url": BASE, "username": "jdoe"},
            "sync": {"root": str(root)},
            "courses": {
                COURSE: {"name": "One", "target": "Shared"},
                OTHER: {"name": "Two", "target": "Shared"},
                "0" * 32: {"name": "Three", "target": "Shared", "exclude": True},
            },
        },
        Path("config.toml"),
    )
    assert cfg.shared_course_dirs() == {root / "Shared": ["One", "Two"]}
    path = Path(paths.config_file())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"[server]\nbase_url = '{BASE}'\nusername = 'jdoe'\n[sync]\nroot = '{root}'\n"
        f"[courses.{COURSE}]\nname = 'One'\ntarget = 'Shared'\n"
        f"[courses.{OTHER}]\nname = 'Two'\ntarget = 'Shared'\n"
    )
    checks = [c for c in run_checks(offline=True) if c.name == "shared folder"]
    assert len(checks) == 1 and checks[0].level is Level.WARN


@respx.mock
async def test_adding_a_course_never_preselects_another_courses_folder(
    course_dir: Path,  # noqa: F811
) -> None:
    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("c")
        await wait_for(pilot, lambda: isinstance(app.screen, CoursesView) and app.screen.entries)
        titles = [e.course.title for e in app.screen.entries]
        app.screen.query_one("DataTable").move_cursor(row=titles.index("Underwater Basket Weaving"))
        await pilot.press("space")
        assert isinstance(app.screen, ChoiceScreen)
        keys = [key for key, _ in app.screen.choices]
        assert keys[0] == NEW_FOLDER  # no folder fits: the new one comes first
        used = keys.index("Example Course")  # Quantum Cooking's folder
        assert "used by Quantum Cooking" in app.screen.choices[used][1]
        await pilot.press(*["down"] * used, "enter")
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.pause(0.5)
        await pilot.press("enter")  # Enter answers No for this question
        await pilot.pause(0.1)
        assert OTHER not in __import__("test_tui").config().courses


# -- #4 no keychain -----------------------------------------------------------------------


def test_session_password_without_keychain(monkeypatch) -> None:
    monkeypatch.delenv("STUDIP_ROUTER_PASSWORD", raising=False)
    assert not auth.has_password(BASE, "nobody")
    auth.remember_for_session(BASE, "nobody", "secret")
    try:
        assert auth.has_password(BASE, "nobody")
        assert auth.get_password(BASE, "nobody") == "secret"
    finally:
        auth._session.clear()


# -- screens: sync preview, details, offline, settings, dates, suggestions ----------------


def test_exclusion_detail_names_the_exclusion() -> None:
    from conftest import remote

    from studip_router.config import DEFAULT_EXCLUDE
    from studip_router.planner import exclusion_detail

    video = remote("VL1.mp4", mime="video/mp4", size=350 * 1024**2)
    assert exclusion_detail(video, DEFAULT_EXCLUDE) == "type video/mp4 (video/*)"
    big = remote("scan.pdf", size=300 * 1024**2)
    assert exclusion_detail(big, DEFAULT_EXCLUDE) == "300 MB > limit 200 MB"
    assert exclusion_detail(remote("a.pdf"), DEFAULT_EXCLUDE) == ""


def test_programs_are_marked_in_the_why_column() -> None:
    from studip_router.tui.common import is_program

    assert is_program("setup.EXE") and is_program("run.sh") and not is_program("a.pdf")


@respx.mock
async def test_preview_with_one_course_drops_the_course_column(
    course_dir: Path,  # noqa: F811
) -> None:
    from textual.widgets import DataTable

    from studip_router.tui.views import SyncView
    from studip_router.tui.widgets import DetailScreen

    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("p")
        await wait_for(pilot, lambda: isinstance(app.screen, SyncView) and app.screen.plan)
        view = app.screen
        table = view.query_one(DataTable)
        labels = [str(c.label) for c in table.columns.values()]
        assert "Course" not in labels and "→ Saved as" in labels
        # Orga.pdf has no category: the details say why it lands in the default folder
        rows = [a.file.name if a.file else "" for a in view.row_actions]
        table.move_cursor(row=rows.index("Orga.pdf"))
        await pilot.press("d")
        assert isinstance(app.screen, DetailScreen)
        text = app.screen.body if hasattr(app.screen, "body") else ""
        text = text or str(app.screen.query("Static").first().render())
        assert "Course: Quantum Cooking" in text and "default folder" in text
        assert COURSE not in text  # the name, not the ID


@respx.mock
async def test_up_to_date_preview_hides_the_empty_table_and_row_keys(
    course_dir: Path,  # noqa: F811
) -> None:
    from textual.widgets import DataTable

    from studip_router.tui.views import SyncView

    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("s")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        view = app.screen
        await wait_for(pilot, lambda: isinstance(view, SyncView) and view.used and not view.running)
        view.action_refresh()
        await wait_for(pilot, lambda: not view.used and view.plan is not None)
        assert not view.query_one(DataTable).display
        assert view.check_action("details", ()) is False
        assert view.check_action("ignore", ()) is False


def test_unreachable_server_gets_plain_words() -> None:
    from studip_router.api import ApiError, Unreachable
    from studip_router.tui.common import error_text

    assert "not reachable" in error_text(Unreachable("network error for x: boom"))
    assert "VPN" in error_text(Unreachable("x"))
    assert "HTTP 500" in error_text(ApiError("HTTP 500 for x"))


def test_status_client_fails_fast_when_offline() -> None:
    import httpx

    from studip_router.api import StudipClient, Unreachable

    slept: list[float] = []
    transport = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("off")))
    client = StudipClient(BASE, "u", "p", max_retries=0, transport=transport, sleep=slept.append)
    with pytest.raises(Unreachable):
        client.me()
    assert slept == []  # no waiting at all


async def test_notifications_are_greyed_without_auto_sync(
    course_dir: Path,  # noqa: F811
    monkeypatch,
) -> None:
    from studip_router.tui.settings import SettingRow, SettingsScreen

    monkeypatch.setattr("studip_router.tui.settings._auto_sync_minutes", lambda: 0)
    app = StudipRouterApp()
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.press("comma")
        await wait_for(pilot, lambda: isinstance(app.screen, SettingsScreen))
        rows = {r.setting.label: r for r in app.screen.query(SettingRow)}
        assert rows["notifications"].inactive
        assert "only with auto-sync" in str(rows["notifications"].render())


def test_far_dates_show_the_year() -> None:
    from studip_router.models import CourseDate

    now = datetime(2026, 11, 28, 12, 0).astimezone()
    fields = CourseDate.__dataclass_fields__
    base = {k: "" for k in fields if k not in ("start", "end", "cancelled")}

    def date_at(days: int) -> CourseDate:
        start = now + timedelta(days=days)
        return CourseDate(**base, start=start, end=start, cancelled=False)  # type: ignore[arg-type]

    assert date_at(30).when(now).count(".") == 2  # "Mon 28.12. 12:00"
    assert str((now + timedelta(days=400)).year) in date_at(400).when(now)


def test_suggestions_that_change_nothing_are_left_out(tmp_path: Path) -> None:
    from conftest import remote

    from studip_router.suggest import suggest_rules

    course = tmp_path / "course"
    for sub in ("Folien", "Übungen", "Sonstiges"):
        (course / sub).mkdir(parents=True)
    files = [remote("a.pdf", folder="Folien"), remote("b.pdf", folder="Übungsblätter")]
    assert len(suggest_rules(files, course, by_name=False)) == 2
    assert suggest_rules(files, course, by_name=False, auto=True) == []


@respx.mock
async def test_home_drops_the_card_on_short_terminals(course_dir: Path) -> None:  # noqa: F811
    from studip_router.tui import HomeScreen

    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(70, 20)) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, HomeScreen))
        await pilot.pause(0.1)
        assert not app.screen.query_one("#next").display
        assert app.screen.query_one("#actions").display


# -- setup flow -----------------------------------------------------------------------------


@respx.mock
async def test_setup_picks_a_university_and_offers_the_defaults(
    tmp_path: Path, monkeypatch
) -> None:
    from textual.widgets import Input, OptionList, Switch

    from studip_router.tui import HomeScreen
    from studip_router.tui.setup import SetupScreen

    install(respx.mock)
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("studip_router.auth.set_password", lambda *a: None)
    installed: list[int] = []
    monkeypatch.setattr("studip_router.schedule.install", lambda m, p=None: installed.append(m))
    monkeypatch.setattr(
        "studip_router.instances.INSTANCES", (("Uni Example", BASE, "Beispielstadt"),)
    )
    app = StudipRouterApp()
    async with app.run_test(size=(120, 50)) as pilot:
        screen = app.screen
        assert isinstance(screen, SetupScreen)
        url = screen.query_one("#url", Input)
        url.value = "beispiel"
        await pilot.pause()
        assert screen.query_one("#unis", OptionList).display
        url.focus()
        await pilot.press("enter")  # the first match
        assert url.value == BASE
        screen.query_one("#username", Input).value = "jdoe"
        screen.query_one("#password", Input).value = "pw"
        await pilot.click("#connect")
        await wait_for(pilot, lambda: screen.query_one("#step2").display)
        await pilot.click("#next")
        await wait_for(pilot, lambda: screen.query_one("#step3").display)
        await pilot.click("#next3")
        await wait_for(pilot, lambda: screen.query_one("#step4").display)
        assert screen.query_one("#auto-sync", Switch).value is False  # offered, not on
        assert screen.query_one("#notify", Switch).value is True
        screen.query_one("#skip-large", Switch).value = False
        await pilot.click("#save")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, HomeScreen))
    from test_tui import config

    cfg = config()
    assert cfg.exclude.mime == () and not cfg.exclude.max_size_mb  # videos too
    assert installed == []  # auto-sync stayed off
