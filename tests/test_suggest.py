from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from conftest import COURSE_ID, remote

from studip_router.config import load
from studip_router.suggest import auto_router, file_category, local_subdirs, suggest_rules
from studip_router.tomlwrite import append_blocks, rule_block


@pytest.fixture
def course_dir(root: Path) -> Path:
    d = root / "Example Course"
    (d / "Klausur" / "Altklausuren").mkdir(parents=True)
    return d


def test_local_subdirs_includes_linked_directories_and_ignores_link_loops(tmp_path: Path) -> None:
    course = tmp_path / "course"
    course.mkdir()
    slides = course / "Slides"
    slides.mkdir()
    (course / "Lecture notes").symlink_to(slides, target_is_directory=True)
    loop = course / "loop"
    loop.symlink_to(loop, target_is_directory=True)
    assert local_subdirs(course) == ["Lecture notes", "Slides"]


def test_suggests_by_folder_name(course_dir: Path) -> None:
    files = [
        remote("Homework 1.pdf", folder="Homework/Assignments"),
        remote("0 Intro.zip", folder="Lecture Slides"),
        remote("lecture-01.pdf", folder="Vorlesung"),
        remote("blatt1.pdf", folder="Übungsblätter"),
        remote("orga.pdf", folder="Allgemeines"),
    ]
    got = {s.rule["match"]["folder"]: s.rule["target"] for s in suggest_rules(files, course_dir)}
    assert got == {
        "Homework*": "Uebungen",
        "Lecture Slides*": "Skript : Alle Folien",
        "Vorlesung*": "Skript : Alle Folien",
        "Übungsblätter*": "Uebungen",
    }


def test_root_files_get_name_rules_and_nested_targets(course_dir: Path) -> None:
    files = [remote("Altklausur_2024.pdf"), remote("Klausur 2023.pdf"), remote("misc.pdf")]
    [s] = suggest_rules(files, course_dir)
    assert s.rule["target"] == "Klausur/Altklausuren"
    assert s.rule["match"]["folder"] == ""
    assert s.files == 2


def test_no_suggestion_without_matching_local_folder(tmp_path: Path) -> None:
    (tmp_path / "Course").mkdir()
    assert suggest_rules([remote("x.pdf", folder="Folien")], tmp_path / "Course") == []


def test_ids_are_unique(course_dir: Path) -> None:
    files = [remote("a.pdf", folder="Folien"), remote("b.pdf", folder="Folien!")]
    ids = [s.rule["id"] for s in suggest_rules(files, course_dir, {"slides-folien"})]
    assert len(ids) == len(set(ids)) and "slides-folien" not in ids


def test_append_rule_blocks_roundtrip(tmp_path: Path, root: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    original = (
        "# my comment\n[server]\nbase_url = 'https://studip.example.edu'\nusername = 'jdoe'\n"
        f"[sync]\nroot = '{root}'\n[courses.{COURSE_ID}]\ntarget = 'Example Course'\n"
        "[courses.other]\nexclude = true\n"
    )
    cfg_file.write_text(original)
    rule = {
        "id": "sheets",
        "match": {"folder": "Übung*", "name_regex": r"blatt (\d+)"},
        "target": "Uebungen",
        "rename": "Uebung_{1:02}{ext}",
    }
    backup = append_blocks(cfg_file, [rule_block(COURSE_ID, rule, "suggested")], "added")
    assert backup.read_text() == original
    assert cfg_file.read_text().startswith("# my comment")
    cfg = load(cfg_file)
    assert cfg.courses[COURSE_ID].rules[0].id == "sheets"
    assert cfg.courses[COURSE_ID].rules[0].match.name_regex.pattern == r"blatt (\d+)"


def test_append_refuses_to_break_config(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[courses.x]\nrules = 1\n")
    with pytest.raises(tomllib.TOMLDecodeError):
        append_blocks(cfg_file, [rule_block("x", {"match": {}, "target": "a"})], "h")
    assert cfg_file.read_text() == "[courses.x]\nrules = 1\n"
    assert not (tmp_path / "config.toml.bak").exists()


def test_session_folders_collapse_into_one_pattern(course_dir: Path) -> None:
    files = [
        remote("s1.pdf", folder="01. Lab-Session am Mo, 02.11.30, 10:00 (Intro)"),
        remote("s2.pdf", folder="02. Lab-Session am Mo, 09.11.30, 10:00 (Vorlesung 2)"),
    ]
    [s] = suggest_rules(files, course_dir)
    assert s.rule["match"]["folder"] == "*Lab-Session*"
    assert s.files == 2 and "+1 more" in s.reason


def test_folder_pattern_keeps_plain_names() -> None:
    from studip_router.suggest import folder_pattern

    assert folder_pattern("Folien") == "Folien*"
    assert folder_pattern("Lecture Slides") == "Lecture Slides*"
    assert folder_pattern("3) Übungen") == "*Übungen*"


@pytest.mark.parametrize(
    ("local", "remote_folder", "expected"),
    [
        (["Übungen"], "Übungsblätter", "Übungen"),
        (["Exercises"], "Homework", "Exercises"),
        (["Hausaufgaben"], "Assignments", "Hausaufgaben"),
        (["Tutorien"], "Tutorium Mo 10-12", "Tutorien"),
        (["Vorlesungsfolien"], "Slides", "Vorlesungsfolien"),
        (["Lecture Notes"], "Folien", "Lecture Notes"),
        (["Exams", "Exams/Past Papers"], "Altklausuren", "Exams/Past Papers"),
        (["Prüfung"], "Klausurvorbereitung", "Prüfung"),
        (["Uebungen", "Uebungen/Loesungen"], "Musterlösungen", "Uebungen/Loesungen"),
        (["Uebungen"], "Lösungen", "Uebungen"),  # no solutions folder: with exercises
    ],
)
def test_generic_folder_names(tmp_path: Path, local, remote_folder, expected) -> None:
    course = tmp_path / "Course"
    for d in local:
        (course / d).mkdir(parents=True)
    [s] = suggest_rules([remote("x.pdf", folder=remote_folder)], course)
    assert s.rule["target"] == expected


def test_archive_folders_are_never_targets(tmp_path: Path) -> None:
    course = tmp_path / "Course"
    for d in ("Sonstiges/old/Übung", "Archiv/Folien"):
        (course / d).mkdir(parents=True)
    assert (
        suggest_rules([remote("x.pdf", folder="Übungen"), remote("y.pdf", folder="Folien")], course)
        == []
    )


def test_nested_remote_folders(tmp_path: Path) -> None:
    course = tmp_path / "Course"
    (course / "Folien").mkdir(parents=True)
    [s] = suggest_rules([remote("x.pdf", folder="Material/Vorlesungsfolien/Teil 1")], course)
    assert s.rule["match"]["folder"] == "Material/Vorlesungsfolien*"


@pytest.mark.parametrize(
    "folder", ["Notebooks", "notebooks", "Notebook", "Material/Notebooks/Woche 1", "notebook-03"]
)
def test_notebook_folders_go_to_the_exercise_folder(folder: str) -> None:
    assert auto_router(["Folien", "Übungen", "Sonstiges"])(folder, "", "") == (
        "exercises",
        "Übungen",
        "folder name",
    )


def test_notebooks_without_an_exercise_folder_stay_with_the_default() -> None:
    assert auto_router(["Folien", "Sonstiges"])("Notebooks", "", "") is None


def test_material_says_nothing() -> None:
    assert auto_router(["Folien", "Übungen", "Klausur"])("Material", "", "") is None


def test_a_rule_still_wins_over_notebook_routing(tmp_path: Path) -> None:
    from studip_router.config import parse
    from studip_router.planner import build_router

    (tmp_path / "K" / "Übungen").mkdir(parents=True)
    (tmp_path / "K" / "Code").mkdir()
    cfg = parse(
        {
            "server": {"base_url": "https://studip.example.edu", "username": "x"},
            "sync": {"root": str(tmp_path)},
            "courses": {
                "c1": {
                    "target": "K",
                    "rules": [{"id": "nb", "match": {"folder": "Notebooks*"}, "target": "Code"}],
                }
            },
        },
        Path("c.toml"),
    )
    route = build_router(cfg, cfg.courses["c1"])(remote("a.ipynb", folder="Notebooks"))
    assert (route.subdir, route.rule_id) == ("Code", "nb")
    other = build_router(cfg, cfg.courses["c1"])(remote("b.ipynb", folder="Lecture Notebooks"))
    assert (other.subdir, other.rule_id) == ("Übungen", "auto:exercises")


# -- automatic routing: folder name, then folder type, then file name ----------------

LOCAL = ["Folien", "Übungen", "Klausur", "Literatur", "Sonstiges"]


def test_file_name_decides_when_the_folder_says_nothing() -> None:
    assert auto_router(LOCAL)("", "", "Uebungsblatt_3.pdf") == ("exercises", "Übungen", "file name")
    assert auto_router(LOCAL)("Allgemeiner Dateiordner", "", "VL03_Einleitung.pdf") == (
        "slides",
        "Folien",
        "file name",
    )
    assert auto_router(LOCAL)("Material", "", "Altklausur_2024.pdf")[:2] == ("exams", "Klausur")


def test_a_telling_folder_name_wins_over_the_file_name() -> None:
    # an exercise sheet the lecturer put next to the slides stays with the slides
    assert auto_router(LOCAL)("Folien", "", "Blatt_3.pdf") == ("slides", "Folien", "folder name")


def test_homework_folder_type_means_exercises() -> None:
    assert auto_router(LOCAL)("Abgabe-Ordner XY", "HomeworkFolder", "x.pdf")[1] == "Übungen"
    assert auto_router(LOCAL)("Irgendwas", "HomeworkFolder", "x.pdf") == (
        "exercises",
        "Übungen",
        "Stud.IP folder type",
    )


def test_nothing_telling_stays_with_the_default_folder() -> None:
    assert auto_router(LOCAL)("Material", "StandardFolder", "Organisatorisches.pdf") is None
    assert auto_router(LOCAL)("", "", "Orga.pdf") is None


def test_reading_needs_its_own_local_folder() -> None:
    assert auto_router(LOCAL)("Literatur", "", "x.pdf") == ("reading", "Literatur", "folder name")
    assert auto_router(["Folien", "Sonstiges"])("Literatur", "", "x.pdf") is None


def test_labor_is_an_exercise_folder() -> None:
    assert auto_router(LOCAL)("Labor", "", "x.pdf")[:2] == ("exercises", "Übungen")


def test_file_category_ignores_the_extension_and_underscores() -> None:
    assert file_category("Loesung_2.pdf") == "solutions"
    assert file_category("script.py") is None  # a "Scripts"/script file is no lecture script
    assert file_category("Beispiel_Blatt.pdf") == "exercises"
