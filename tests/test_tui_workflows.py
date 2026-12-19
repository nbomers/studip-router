"""Interaction regressions for small terminals and state transitions."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event

import httpx
import pytest
import respx
from conftest import COURSE_ID, FakeDownloads, remote
from fake_studip import API, BASE, COURSE, OTHER, _page, install
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    RichLog,
    SelectionList,
    Static,
    TabbedContent,
)

from studip_router import paths
from studip_router.executor import execute
from studip_router.news import News
from studip_router.planner import Kind, plan_course
from studip_router.state import State
from studip_router.tui import ConfirmScreen, HomeScreen, StudipRouterApp, sync_view
from studip_router.tui.common import file_label
from studip_router.tui.maintenance_views import ReorganizeView
from studip_router.tui.rule_view import RulesView
from studip_router.tui.widgets import ChoiceScreen, DetailScreen


@pytest.fixture
def configured(root, monkeypatch):
    cfg = paths.config_file()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[server]\nbase_url="{BASE}"\nusername="u"\n[sync]\nroot="{root}"\n'
        f'[courses.{COURSE}]\nname="Cooking"\ntarget="Example Course"\n'
    )
    monkeypatch.setenv("STUDIP_ROUTER_PASSWORD", "test-only")
    return cfg


async def wait(pilot, ready):
    for _ in range(100):
        await pilot.pause(0.03)
        if ready():
            return
    raise AssertionError("Expected screen state was not reached")


def status(view):
    return str(view.query_one("#status", Static).render())


@respx.mock
async def test_ignore_invalidates_plan_before_refresh_and_rejects_late_result(
    configured, monkeypatch
):
    install(respx.mock)
    app = StudipRouterApp()
    gate, finished = Event(), Event()
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.press("p")
        view = app.screen
        await wait(pilot, lambda: view.plan)
        old = view.plan
        build = sync_view.build_plan

        def delayed(*args, **kwargs):
            gate.wait(5)
            finished.set()
            return old

        monkeypatch.setattr(sync_view, "build_plan", delayed)
        try:
            assert view.row_actions[0].file.name == "Orga.pdf"
            await pilot.press("i", "s", "y")
            assert app.screen is view and view.plan is None and not view.row_actions
            monkeypatch.setattr(sync_view, "build_plan", build)
            await pilot.press("ctrl+r")
            await wait(pilot, lambda: view.plan)
            current = view.plan
        finally:
            gate.set()
        await wait(pilot, finished.is_set)
        assert current is view.plan and current is not old
        await pilot.press("s", "y")
        await wait(pilot, lambda: view.used and not view.running)
        with State(paths.state_db()) as db:
            assert "f-misc" in db.ignored_ids()
            assert db.get("f-misc") is None
            assert len(db.all()) == 2


@respx.mock
@pytest.mark.parametrize("stop", [True, False])
async def test_filter_cannot_restore_spent_plan_or_act_on_hidden_rows(
    configured, monkeypatch, stop
):
    install(respx.mock)
    app = StudipRouterApp()
    gate = Event()
    execute_plan = sync_view.execute_plan

    def delayed(*args, **kwargs):
        gate.wait(5)
        return execute_plan(*args, **kwargs)

    monkeypatch.setattr(sync_view, "execute_plan", delayed)
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.press("p")
        view = app.screen
        await wait(pilot, lambda: view.plan)
        await pilot.press("slash", "z", "z", "enter")
        assert "No matches" in status(view) and view.query_one(Input).has_focus
        await pilot.press("escape", "slash", "o", "r", "g", "a", "enter")
        assert "1 of 3" in status(view) and "all 3" in status(view)
        await pilot.press("s")
        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.query_one("#review").region.right <= 60
        try:
            await pilot.press("y", "v", "right_square_bracket", "slash", "comma")
            assert app.screen is view and not view.query_one(Footer).display
            assert 0 < view.query_one("#btn-stop").region.right <= 60
            if stop:
                assert await pilot.click("#btn-stop")
                assert view.cancel
            assert view.running and view.query_one(RichLog).display
            assert view.query_one("#progress").display
            assert not view.query_one(DataTable).display
            assert not view.query_one(Input).display
        finally:
            gate.set()
        await wait(pilot, lambda: not view.running)
        assert view.query_one(Footer).display
        assert not view.query_one("#btn-stop").display
        if stop:
            assert "Stopped" in status(view)
        await pilot.press("v", "d", "i", "plus", "slash")
        assert app.screen is view and view.plan is None and not view.row_actions
        assert view.query_one(RichLog).display
        with State(paths.state_db()) as db:
            assert len(db.all()) == (0 if stop else 3) and not db.ignored_ids()
        await pilot.press("escape")
        assert isinstance(app.screen, HomeScreen)


@respx.mock
@pytest.mark.parametrize(("code", "reason"), [(400, "Could not read"), (403, "Access denied")])
async def test_incomplete_plan_is_reported_at_every_stage(configured, code, reason):
    configured.write_text(
        configured.read_text() + f'[courses.{OTHER}]\nname="Basket"\ntarget="Other"\n'
    )
    install(respx.mock)
    respx.get(f"{API}/courses/{OTHER}/folders").mock(
        return_value=httpx.Response(200, json=_page([]))
    )
    respx.get(f"{API}/courses/{OTHER}/file-refs").mock(return_value=httpx.Response(code))
    app = StudipRouterApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        view = app.screen
        await wait(pilot, lambda: view.plan)
        assert reason in status(view) and "Basket" in status(view)
        await pilot.press("s")
        assert "1 of 2 courses checked" in app.screen.detail
        assert reason in app.screen.detail
        await pilot.press("y")
        await wait(pilot, lambda: view.used and not view.running)
        assert "Partial sync" in status(view) and "1 unavailable" in status(view)
        await pilot.press("enter")
        await wait(pilot, lambda: view.plan)
        assert "Incomplete" in status(view) and "up to date" not in status(view)


@respx.mock
async def test_stored_file_rule_and_move_are_separate(configured, root):
    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("s")
        await wait(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await wait(pilot, lambda: app.screen.used and not app.screen.running)
        await pilot.press("escape", "r", "p")
        rules = app.screen
        assert isinstance(rules, RulesView)
        assert any(r.remote_name == "Orga.pdf" for r in rules.stored)
        await pilot.press("plus")
        assert isinstance(app.screen, ChoiceScreen)
        app.screen.dismiss("file")
        await wait(
            pilot,
            lambda: isinstance(app.screen, ChoiceScreen) and "Uebungen" in dict(app.screen.choices),
        )
        app.screen.dismiss("Uebungen")
        await wait(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "Orga.pdf" in app.screen.detail
        await pilot.press("y")
        await wait(pilot, lambda: app.cfg.courses[COURSE].rules)
        rule = app.cfg.courses[COURSE].rules[-1]
        assert rule.match.test(remote("Orga.pdf", id="f-misc"))[0]
        assert not rule.match.test(remote("Orga.pdf", id="another-id"))[0]
        original = root / "Example Course" / "Sonstiges" / "Orga.pdf"
        dest = original.parent.parent / "Uebungen" / original.name
        assert original.exists() and not dest.exists()
        rules.query_one(TabbedContent).active = "tab-list"
        await pilot.pause()
        rules.query_one("#rules-table", DataTable).focus()
        await pilot.press("enter")
        assert isinstance(app.screen, DetailScreen) and "f-misc" in app.screen.body
        await pilot.press("escape", "t")
        assert rules.query_one("#test-name", Input).value == "Orga.pdf"
        await wait(pilot, lambda: rules.query_one(TabbedContent).active == "tab-test")
        assert "Uebungen" in str(rules.query_one("#test-result", Static).render())
        await pilot.click("#--content-tab-tab-default")
        await wait(pilot, lambda: rules.query_one("#reorganize").region.width)
        assert await pilot.click("#reorganize")
        await wait(pilot, lambda: isinstance(app.screen, ReorganizeView) and app.screen.moves)
        assert app.screen.moves[0].dst == dest
        dest.write_text("occupied")
        await pilot.press("ctrl+r")
        await wait(pilot, lambda: "1 blocked" in status(app.screen))
        assert "0 movable" in status(app.screen) and "already exists" in status(app.screen)
        assert app.screen.query_one("#btn-apply", Button).disabled


@respx.mock
async def test_narrow_news_stays_unread_until_opened(configured):
    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.press("a")
        await wait(pilot, lambda: app.screen.items)
        app.screen.fill([News(i, COURSE, "Cooking", i, "text", None) for i in ("one", "two")])
        await pilot.pause()
        await pilot.press("down", "escape")
        with State(paths.state_db()) as db:
            assert not db.news_seen(["one", "two"])
        await pilot.press("a")
        await wait(pilot, lambda: app.screen.items)
        await pilot.press("v")
        with State(paths.state_db()) as db:
            assert db.news_seen(["n1"]) == {"n1"}


@respx.mock
async def test_setup_preserves_draft_and_primary_buttons(root, monkeypatch):
    install(respx.mock)
    monkeypatch.setenv("HOME", str(root.parent))
    app = StudipRouterApp()
    async with app.run_test(size=(60, 18)) as pilot:
        view = app.screen
        for key, value in (("url", BASE), ("username", "student"), ("password", "example")):
            view.query_one("#" + key, Input).value = value
        await pilot.click("#connect")
        await wait(pilot, lambda: view.query_one("#step2").display)
        await pilot.click("#next")
        await wait(pilot, lambda: view.query_one("#step3").display)
        assert view.query_one("#next3").region.right <= 60
        selection = view.query_one(SelectionList)
        selection.deselect_all()
        view.names[0] = "Custom"
        view.query_one("#course-folders", Input).value = "A, B"
        await pilot.press("escape", "enter")
        assert selection.has_focus and not selection.selected
        assert view.names[0] == "Custom"
        assert view.query_one("#course-folders", Input).value == "A, B"


def test_identical_update_preserves_history_and_output_name(cfg, state):
    file = remote("a.pdf")

    def run(f):
        plan = plan_course(cfg, cfg.courses[COURSE_ID], [f], state.for_course(COURSE_ID))
        execute(plan, state, FakeDownloads(), run_id=1)
        return plan.actions[0]

    run(file)
    old = replace(state.get(file.id), synced_at="2025-01-01T10:00:00+00:00")
    state.upsert(old)
    refreshed = run(replace(file, chdate=file.chdate + timedelta(days=1)))
    assert refreshed.kind is Kind.REFRESH
    assert refreshed.dest == Path(old.local_path)
    assert state.get(file.id).synced_at == old.synced_at


def test_last_success_ignores_moves_and_interrupted_runs(state):
    success = state.start_run("sync")
    state.finish_run(success, {"new": 3})
    stopped = state.start_run("sync")
    state.finish_run(stopped, {"interrupted": True})
    state.finish_run(state.start_run("reorganize"), {"moved": 1})
    state.finish_run(state.start_run("undo"), {"undone": 1})
    assert state.last_sync()["run_id"] == stopped
    assert state.last_sync(successful=True)["run_id"] == success


def test_middle_numbers_survive_clipping():
    labels = {
        file_label(f"Lecture on cooking {n:02} and gardening fundamentals.pdf", 24)
        for n in range(25)
    }
    assert len(labels) == 25


@respx.mock
async def test_history_filter_search_and_resume(configured, monkeypatch):
    from studip_router.tui.activity_views import HistoryView

    monkeypatch.setattr(HistoryView, "PAGE", 1)
    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("s")
        await wait(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await wait(pilot, lambda: app.screen.used and not app.screen.running)
        await pilot.press("w")
        view = app.screen
        assert isinstance(view, HistoryView) and view.has_next
        await pilot.press("right_square_bracket")
        assert view.page == 1
        await pilot.press("slash", "o", "r", "g", "a", "enter")
        assert view.page == 0 and not view.has_next
        assert view._selected_record().file_id == "f-misc"
        await pilot.press("i")
        assert "Resume sync" in str(view.query_one("#btn-ignore", Button).label)
        await pilot.press("i", "escape", "g", "g")
        assert "Archived" in status(view)
        assert not view._records and view.query_one("#btn-open", Button).disabled
        with State(paths.state_db()) as db:
            assert not db.ignored_ids()


@respx.mock
async def test_course_folder_builds_only_that_pdf_and_all_is_explicit(configured, monkeypatch):
    from studip_router.sync import MergeOutcome
    from studip_router.tui import maintenance_views

    configured.write_text(
        configured.read_text() + f'[courses.{OTHER}]\ntarget="Other"\n'
        'merge={source="Slides",output="Test.pdf"}\n'
    )
    seen = []

    def record(cfg, state, courses):
        seen.extend(c.id for c in courses)
        return [
            MergeOutcome(
                c.id, str(cfg.course_dir(c) / c.merge.source / c.merge.output), True, "done"
            )
            for c in courses
        ]

    monkeypatch.setattr(maintenance_views, "run_merges", record)
    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("m", "enter")
        assert isinstance(app.screen, ChoiceScreen)
        app.screen.dismiss("Uebungen")
        await wait(
            pilot,
            lambda: isinstance(app.screen, maintenance_views.MergeView) and app.screen.results,
        )
        assert seen == [COURSE]
        assert "Uebungen/All slides.pdf" in status(app.screen)
        await pilot.press("m")
        await wait(pilot, lambda: len(seen) == 3)
        assert seen == [COURSE, COURSE, OTHER]


@respx.mock
async def test_overflow_commands_use_their_original_handlers(configured):
    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.press("p")
        view = app.screen
        await wait(pilot, lambda: view.plan)
        for width, height in ((110, 30), (80, 24), (60, 18)):
            await pilot.resize_terminal(width, height)
            await pilot.pause()
            for b in view.query(".action-bar Button"):
                if b.display:
                    assert 0 <= b.region.x < b.region.right <= width
        assert await pilot.click(".overflow")
        assert isinstance(app.screen, ChoiceScreen)
        choices = {b.id: b for b, _ in app.screen.choices}
        app.screen.dismiss(choices["btn-filter"])
        await wait(pilot, lambda: view.query_one(Input).has_focus)


@respx.mock
async def test_overwrite_requires_positive_choice(configured):
    from studip_router.tui.settings import AdvancedToggle, SettingRow

    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.press("comma")
        app.screen.query_one(AdvancedToggle).focus()
        await pilot.press("enter")
        row = next(
            r for r in app.screen.query(SettingRow) if r.setting.keys == ("sync", "on_update")
        )
        row.focus()
        await pilot.press("right")
        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.query_one("#no").has_focus
        await pilot.pause(0.45)
        await pilot.press("enter")
        assert app.cfg.on_update == "version"


@respx.mock
async def test_home_brand_and_actions_fit_when_resizing(configured):
    from textual.widgets import OptionList

    install(respx.mock)
    app = StudipRouterApp()
    async with app.run_test(size=(80, 24)) as pilot:
        home = app.screen
        menu = home.query_one("#actions", OptionList)
        await wait(pilot, lambda: menu.get_option_at_index(0).id == "next:c")
        assert home.query_one("#signet").display
        assert "Stud.IP" in str(home.query_one("#logo", Static).render())
        assert "1 new course" not in str(menu.get_option_at_index(0).prompt)
        await pilot.resize_terminal(60, 18)
        await pilot.pause()
        assert not home.query_one("#signet").display
        assert "1 new course" in str(menu.get_option_at_index(0).prompt)
        await pilot.press("plus")
        assert menu.highlighted == menu.get_option_index("r")
        assert menu.region.bottom <= home.query_one(Footer).region.y
        await pilot.press("escape")
        assert not home.more and menu.highlighted == 0
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert home.query_one("#signet").display
        assert "1 new course" not in str(menu.get_option_at_index(0).prompt)
