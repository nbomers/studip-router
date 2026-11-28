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
