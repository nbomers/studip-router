# Contributing

Thanks for helping! Bug reports with `studip doctor` output (remove anything personal) and pull requests are welcome.

## Setup

```bash
git clone https://github.com/nbomers/studip-router && cd studip-router
uv sync --locked             # creates .venv with dev dependencies
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run studip --help
```

Working inside iCloud Drive/Dropbox? Point the venv elsewhere so it is not synced, e.g. `ln -s .venv.nosync .venv` before `uv sync`.

## Ground rules

- **Never delete user files**, never overwrite without the configured policy, never read iCloud-evicted files implicitly. New features must keep these invariants (see [docs/DESIGN.md](docs/DESIGN.md)).
- **Planner and executor stay separate**: the planner decides, the executor only performs. Dry run must show exactly what a real run does.
- **No real data in the repository**: no real course names, IDs, user names, paths or tokens — not in tests, fixtures, screenshots or commit messages. Tests use the fake Stud.IP in `tests/fake_studip.py`.
- **One way into the user's folders**: write with `fsutil.atomic_writer` (or move with
  `fsutil.publish` / `move_no_clobber`). They never replace an existing file; to replace
  one on purpose, pass `may_replace`, a check that runs right before the replace.
  No `os.replace`/`os.rename` onto user files elsewhere.
- **No secrets in logs**, not even at debug level.
- Tests for every behaviour change (`pytest`, API mocked with `respx`, TUI via Textual's `run_test`).
- Conventional commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`).

## Layout

```
src/studip_router/
  api.py          Stud.IP JSON:API client (pagination, retries, streaming)
  config.py       TOML loading + validation with key paths in errors
  config_edit.py  change single values, keeping comments (tomlkit)
  rules.py        routing rules        rename.py     rename engine
  planner.py      remote x state x disk -> actions (pure, read-only)
  executor.py     performs actions atomically, verifies downloads
  sync.py         course/semester selection, running plans, merges
  state.py        SQLite state         fsutil.py     names, NFC, iCloud, atomic writes
  suggest.py      rule suggestions     postprocess.py  unzip, PDF unlock + merge
  reorganize.py   reorganize/undo      news.py, notify.py, schedule.py, doctor.py
  dates.py        course date changes, exams   ics.py  calendar export (`dates --ics`)
  semester.py     semester change: new courses, archiving
  update_hold.py  check after an update (background sync waits)
  new_version.py  opt-in PyPI check (`[ui] update_check`)
  sorting_report.py  text of a "sorted wrong" report (`b` in the preview)
  auth.py         keychain (Stud.IP and PDF passwords)
  models.py       shared data types    paths.py      config/state locations, profiles
  report.py       tables, summaries    tomlwrite.py  appending rule blocks
  wizard.py       setup helpers        cli.py        typer CLI
  tui/            Textual UI: app.py (home), workflow screens, settings, setup and widgets
  completions/    zsh, bash and fish scripts (`studip completion`)
scripts/
  make_screenshots.py   README screenshots (fake data)
  benchmark_local.py    offline planner benchmark (synthetic files)
  homebrew_formula.py   Homebrew formula for a released version
```

Screenshots in the README come from `uv run python scripts/make_screenshots.py` (fake data only).

Run `uv run python scripts/benchmark_local.py` to measure planning and
reorganization with 1,000, 10,000 and 50,000 local files. Compare revisions on
the same machine. The benchmark uses disposable files and no Stud.IP connection.

## Releases

1. Move the `[Unreleased]` changes in `CHANGELOG.md` under a new `## [X.Y.Z] - date`
   heading and add its compare link at the bottom.
2. Set the same version in `pyproject.toml` and `src/studip_router/__init__.py`,
   then `uv lock`.
3. If `.github/workflows/release.yml` or one of its actions changed since the last
   release (Dependabot bumps included), run it by hand first: *Actions → Release →
   Run workflow*. That is a dry run: checks, build and artifact hand-over, no upload.
4. Check the release candidate against a **real** Stud.IP instance with a real (test)
   account, from the branch (`uv run studip …`), not only against `tests/fake_studip.py`:
   - `studip doctor` - every check ✓ or explained
   - `studip sync --dry-run` - the plan looks right, no unexpected `!` (default folder)
     or `✗`; exit code 0 unless something really needs you
   - `studip` (UI): home screen status arrives, `p` preview, `s` sync, Enter again
     after the sync (must reload, never re-run), `a` announcements, `,` settings
   - when the state schema changed: open a copy of an old state database once
     (a profile needs both files: `mkdir -p ~/.config/studip-router/profiles`, copy
     `~/.config/studip-router/config.toml` to
     `~/.config/studip-router/profiles/smoke.toml` and
     `~/.local/state/studip-router/state.sqlite` to `state-smoke.sqlite` in the same
     folder, then `STUDIP_ROUTER_PROFILE=smoke uv run studip sync --dry-run`)
   Write down in the pull request which instance and version were checked.
5. Merge to `main`, then tag and push: `git tag vX.Y.Z && git push origin vX.Y.Z`.

The `Release` workflow checks that tag, versions and changelog agree, runs the
checks and tests, builds, smoke-tests the wheel and publishes to PyPI via Trusted
Publishing (environment `pypi`). A tag that does not match stops before anything
is uploaded; PyPI never accepts the same version twice, so fix it with a new version.

6. **Homebrew** (once the tap `nbomers/homebrew-tap` exists): when the version is on
   PyPI, write the formula and test it on a Mac before pushing it to the tap:

   ```bash
   uv run python scripts/homebrew_formula.py X.Y.Z > ../homebrew-tap/Formula/studip-router.rb
   ```

   ```bash
   brew install --build-from-source ../homebrew-tap/Formula/studip-router.rb && brew test studip-router && brew audit --strict studip-router
   ```

   The formula pins every dependency from `uv.lock` and takes `cryptography` from
   Homebrew. Users install with `brew install nbomers/tap/studip-router`.
