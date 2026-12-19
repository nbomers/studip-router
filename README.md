# studip-router — Stud.IP files, sorted into *your* folders

[Terms](docs/USAGE.md#terms-in-one-sentence) ·
[Quick start](#quick-start) ·
[Usage](docs/USAGE.md#usage) ·
[Configuration](docs/CONFIGURATION.md#configuration) ·
[Commands](docs/CONFIGURATION.md#command-reference) ·
[FAQ](docs/USAGE.md#faq) ·
[Troubleshooting](docs/TROUBLESHOOTING.md#troubleshooting)

[![CI](https://github.com/nbomers/studip-router/actions/workflows/ci.yml/badge.svg)](https://github.com/nbomers/studip-router/actions/workflows/ci.yml)
[![Python 3.11–3.14](https://img.shields.io/badge/python-3.11--3.14-3776ab?logo=python&logoColor=white)](#installation)
[![macOS | Linux](https://img.shields.io/badge/os-macOS%20%7C%20Linux-555555)](#requirements)
[![License MIT](https://img.shields.io/badge/License-MIT-2e7d32)](https://github.com/nbomers/studip-router/blob/main/LICENSE)

`studip-router` downloads your Stud.IP course files into the folders you already
use, such as `Übungen`, `Slides` or `Exams/Past papers`. It can sort by the folder
and file names on Stud.IP or apply your own routing and renaming rules per course.

```bash
studip
```

Press `p` to preview file destinations, or `s` to see the sync confirmation.
Confirm to download. Later syncs transfer new or changed files and restore
missing local copies of files you still sync.

![Home screen of the terminal UI](https://raw.githubusercontent.com/nbomers/studip-router/main/docs/screenshots/menu.svg)

<sub>The home screen suggests a next step. Use the arrow keys and Enter, or the
letter shortcuts. Press `+` for more actions and Esc to collapse the menu.
The screenshots use fictional course data.</sub>

## What's new in 0.7.0

- **Preview and sync** are both on the home screen. The confirmation shows
  example files and destinations, with a shortcut back to the full plan.
- **What's new** can search saved files and paths and filter by active or
  archived courses. **Rules → Default folders** lets you create a rule for a
  saved file and review the resulting moves separately.
- **Sync planning** skips the recursive local file scan for courses that are
  already up to date and reuses folder matches and conflict numbers when
  planning new files. A skip rule also applies to previously synced files.

See the [changelog](CHANGELOG.md) for the full list and
[keyboard shortcuts](docs/USABILITY.md) for the redesigned screens.

> [!IMPORTANT]
> **Needs a Stud.IP password.** The tool logs in to the Stud.IP JSON:API with
> username and password (local or LDAP accounts). Accounts that only log in via
> SSO (Shibboleth/OIDC) or with two-factor authentication are
> [not supported yet](#requirements).

---

## Guides

- [Usage, keyboard shortcuts and common workflows](docs/USAGE.md)
- [Configuration and command reference](docs/CONFIGURATION.md)
- [Troubleshooting and recovery](docs/TROUBLESHOOTING.md)
- [Sorting, previews and language conventions](docs/USABILITY.md)
- [Security policy](SECURITY.md)

Course-specific routing rules and PDF merge settings are configured in TOML; the
settings screen covers the common options and groups the rest under Advanced.

## Features

| | |
|---|---|
| **Preview before downloading** | Search and page through the full plan, inspect file destinations and review a summary before confirming. |
| **Incremental sync** | Transfers new, changed or locally missing files. |
| **Rule-based routing** | per course, first match wins: Stud.IP folder, folder type, file name (glob/regex), extension, MIME type, size, date, description. |
| **Automatic routing** | a file no rule matches still lands in the right folder when its Stud.IP folder says what it is (`Übungen`, `Tutorium`, `Notebooks`, `Folien`, `Slides`, `Vorlesung`, …) — also for folders created mid-semester. |
| **Rule suggestions** | understand German and English folder names on both sides (`Übungsblätter`, `Homework`, `Tutorium …` → your `Exercises`/`Übungen`/… folder) — including courses with one folder per session. |
| **Renaming** | templates with regex groups (`Blatt (\d+)` → `Exercise_{1:02}{ext}`), zero padding, umlauts, spaces, prefixes. |
| **Settings screen** | essentials plus advanced options, change with ←/→ (or `h`/`l`), saved immediately; `u` undoes the last change — comments in your config file are kept. |
| **Knows your existing files** | hand-downloaded files are recognised (even as `Name_with_underscores.pdf`); a file you moved within the course folder is followed. |
| **Updates become versions** | changed files are saved as `name_v2.pdf` by default. Matching file metadata or verified identical content can avoid duplicate copies. |
| **Robust** | a failing course is reported while all others still sync; messy names, interrupted transfers, HTML error pages, broken ZIPs and iCloud are handled — see [tricky files](docs/USAGE.md#tricky-files). |
| **Background sync** | with desktop notifications, also about problems; a failed login pauses it so a changed password cannot lock your account. |
| **Changed dates** | after each sync: cancelled, moved and re-roomed course dates and new exam dates — in the summary and as a notification; `studip dates` lists upcoming exams. |
| **Locked PDFs** | one shared PDF password per course (keychain) — PDFs locked with it are stored without it; see [FAQ](docs/USAGE.md#faq). |
| **Extras** | Courseware files (opt-in), announcements, ZIP extraction, merged slide PDFs, never-download list, `--json` output, profiles. |

---


## Quick start

```bash
uv tool install studip-router
```

```bash
studip
```

The first start opens a four-step setup. It suggests folder and sync defaults
and asks for your account details.

| Step | Asks for | Prefilled with |
|---|---|---|
| **1/4** | your university or Stud.IP address, username and password | 37 Stud.IP installations and automatic cleanup of addresses copied from the browser. The OS keychain stores the password if available. |
| **2/4** | where your course folders live | the best match among existing course folders, or a new semester folder under `Uni` in iCloud Drive or Documents |
| **3/4** | which courses to sync, their folder names, the subfolders of new course folders, the default folder | the courses that already have a folder plus every course of the newest semester; short folder names (`Introduction to X` → `X`, `r` renames); the subfolders your existing course folders share — otherwise `Folien, Übungen, Klausur, Sonstiges` |
| **4/4** | background sync, notifications, videos and large files | auto-sync **off** (offered every 2 h), notifications on, videos and files over 200 MB skipped |

Set up shortly before a semester starts (within 60 days), the setup offers that
semester's courses too and names the new folder after it.

Missing folders are created after one confirmation, each course folder with the
same subfolders. Because their names say what they hold, files land in the right
one when automatic sorting finds a match.

<p align="center">
  <img src="https://raw.githubusercontent.com/nbomers/studip-router/main/docs/screenshots/setup-folders.svg" width="49%" alt="Setup step 2: the folder that already holds your courses is suggested first">
  <img src="https://raw.githubusercontent.com/nbomers/studip-router/main/docs/screenshots/setup-courses.svg" width="49%" alt="Setup step 3: courses, subfolders of new course folders, default folder">
</p>

After setup, use `p` to preview and `s` to sync. For a command-line setup,
run `studip init`.

---


## Requirements

- Python 3.11+, macOS or Linux. **Windows is not supported** (not tested; background
  sync and notifications do not exist there).
- For password storage, use macOS Keychain or a Secret Service keyring on Linux
  (GNOME Keyring or KWallet). Without a keychain, sign in at each start or set
  `STUDIP_ROUTER_PASSWORD` for headless use. See [troubleshooting](docs/TROUBLESHOOTING.md#troubleshooting).
- A Stud.IP instance with the **JSON:API enabled** and **username/password login**
  (local or LDAP accounts). Check: `https://<your-studip>/jsonapi.php/v1/discovery`
  must open in a browser.
- SSO-only accounts (Shibboleth/OIDC without a Stud.IP password) and two-factor
  authentication are not supported yet — contributions welcome, see
  [docs/DESIGN.md](https://github.com/nbomers/studip-router/blob/main/docs/DESIGN.md).


## Installation

| Tool | Install | Update |
|---|---|---|
| [uv](https://docs.astral.sh/uv/) | `uv tool install studip-router` | `uv tool upgrade studip-router` |
| [pipx](https://pipx.pypa.io/) | `pipx install studip-router` | `pipx upgrade studip-router` |
| pip (in a [venv](https://docs.python.org/3/library/venv.html)) | `python3 -m venv ~/.venvs/studip && ~/.venvs/studip/bin/pip install studip-router` | `~/.venvs/studip/bin/pip install -U studip-router` |

**After an update** the background sync checks whether the new version would put
files you already have into other folders. If so, it waits (at most three days)
and sends one notification; opening `studip` or one `studip sync` by hand ends the
wait, and `o` moves the files if you agree.

`uv` and `pipx` put the `studip` command on your `PATH` and keep it apart from other
Python packages. Plain `pip install studip-router` into the system Python is refused
by Homebrew and most Linux distributions ("externally-managed-environment"); with a
venv, call `~/.venvs/studip/bin/studip` or link it into a folder on your `PATH`.

Releases come from [PyPI](https://pypi.org/project/studip-router/), built and
uploaded by this repository's GitHub Actions ([changes](https://github.com/nbomers/studip-router/blob/main/CHANGELOG.md)). A specific
version is selected with `uv tool install studip-router==0.7.0`. To install `uv`, see its
[installation](https://docs.astral.sh/uv/getting-started/installation/) (one command;
it brings its own Python). The unreleased state of `main`:
`uv tool install git+https://github.com/nbomers/studip-router`.

> [!TIP]
> Working on the code? Avoid an editable install from an iCloud/Dropbox folder for
> daily use: if the sources are evicted, the command stops working.
> `studip doctor` warns about it.

<details>
<summary><b>Shell completions (zsh, bash, fish)</b></summary>

zsh (the macOS default):

```bash
mkdir -p ~/.zfunc && studip completion zsh > ~/.zfunc/_studip
```

Then add `fpath=(~/.zfunc $fpath)` to `~/.zshrc` before `compinit`.

bash:

```bash
mkdir -p ~/.local/share/bash-completion/completions && studip completion bash > ~/.local/share/bash-completion/completions/studip
```

fish:

```bash
studip completion fish > ~/.config/fish/completions/studip.fish
```

Completes subcommands, flags and your course folders. Run the command again after
an update. `shell/studip.fish` is an optional fish wrapper for running from a
source checkout.

</details>

---


## Terms of use

The tool logs in with your own account and only reads what you can see in the
browser. Check whether your university's terms of use allow automated access; keep
the background interval reasonable (at least 15 minutes is enforced, 2 hours is the
default). Licensed course material stays licensed after it is downloaded or
unlocked.


## Development

```bash
uv sync --locked
```

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check .
```

```bash
uv run mypy
```

Ground rules, layout and conventions: [CONTRIBUTING.md](https://github.com/nbomers/studip-router/blob/main/CONTRIBUTING.md).
Invariants, architecture and the Stud.IP API calls: [docs/DESIGN.md](https://github.com/nbomers/studip-router/blob/main/docs/DESIGN.md).
Changes: [CHANGELOG.md](https://github.com/nbomers/studip-router/blob/main/CHANGELOG.md).


## Use of AI

The code was written with Claude (Anthropic) via
[Claude Code](https://claude.com/claude-code); the commits say so in their
`Co-Authored-By` lines. What for:

- **Writing code** — modules, the terminal UI and the tests; run and checked
  with `pytest` and `ruff` before being adopted.
- **Review and debugging** — e.g. file names with decomposed umlauts (NFD) on
  Linux.
- **Documentation** — this README, the design notes and the changelog.

Tests run against a fake Stud.IP (`tests/fake_studip.py`); no real course data,
IDs or accounts are in the repository.


## Credits

| | License | Use |
|---|---|---|
| [Stud.IP](https://www.studip.de) JSON:API | — | the data source |
| [HTTPX](https://www.python-httpx.org) | BSD-3-Clause | HTTP client |
| [Typer](https://typer.tiangolo.com) | MIT | command line |
| [Textual](https://textual.textualize.io) | MIT | terminal UI |
| [keyring](https://github.com/jaraco/keyring) | MIT | password in the OS keychain |
| [tomlkit](https://github.com/python-poetry/tomlkit) | MIT | config edits that keep comments |
| [pypdf](https://github.com/py-pdf/pypdf) | BSD-3-Clause | merged slide PDFs, unlocking PDFs |
| [cryptography](https://github.com/pyca/cryptography) | Apache-2.0 / BSD-3-Clause | AES for locked PDFs |
| [platformdirs](https://github.com/tox-dev/platformdirs) | MIT | config, state and log paths |
| [truststore](https://github.com/sethmlarson/truststore) | MIT | the operating system's certificates |


## License

The code is under the [MIT license](https://github.com/nbomers/studip-router/blob/main/LICENSE).

Not affiliated with the Stud.IP e.V. or any university.
