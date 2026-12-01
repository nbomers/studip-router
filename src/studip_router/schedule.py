"""Opt-in background sync: a launchd agent on macOS, a systemd user timer on Linux.

Nothing here runs unless the user calls `studip schedule install`.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import paths

LABEL = "io.github.studip-router.sync"


@dataclass(frozen=True)
class ScheduleStatus:
    installed: bool
    path: Path
    interval_minutes: int | None
    loaded: bool
    detail: str = ""


def executable() -> str:
    """Absolute path of *this* installation's `studip` command for the scheduler.

    The script next to the running interpreter comes first: another tool called
    `studip` earlier in PATH must never be scheduled instead.
    """
    name = "studip.exe" if sys.platform == "win32" else "studip"
    for candidate in (Path(sys.executable).parent / name, Path(sys.argv[0])):
        if candidate.name == name and candidate.is_file():
            return str(candidate.absolute())
    found = shutil.which("studip")
    return str(Path(found).absolute()) if found else str(Path(sys.argv[0]).absolute())


def executable_warning(exe: str) -> str | None:
    if "Mobile Documents" in exe or "/.venv" in exe or ".venv.nosync" in exe:
        return (
            "the scheduler would run studip from a project checkout; install it with "
            "`uv tool install .` (or pipx) first so the job keeps working"
        )
    return None


def label(profile: str | None = None) -> str:
    return LABEL + (f".{profile}" if profile else "")


def _unit(profile: str | None) -> str:
    return "studip-router" + (f"-{profile}" if profile else "")


def _plist_path(profile: str | None = None) -> Path:
    return Path("~/Library/LaunchAgents").expanduser() / f"{label(profile)}.plist"


def _systemd_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "systemd" / "user"


def job_environment(profile: str | None = None) -> dict[str, str]:
    """Pin data paths at installation; never persist credential variables."""
    return {
        "STUDIP_ROUTER_CONFIG": str(paths.config_file_for(profile).absolute()),
        "STUDIP_ROUTER_STATE_DIR": str(paths.state_dir().absolute()),
    }


def launchd_plist(exe: str, minutes: int, profile: str | None) -> dict:
    args = [exe]
    if profile:
        args += ["--profile", profile]
    args += ["sync", "--notify", "--quiet"]
    log_name = f"scheduler-{profile}.log" if profile else "scheduler.log"
    log = str(paths.state_dir() / log_name)
    return {
        "Label": label(profile),
        "ProgramArguments": args,
        "StartInterval": minutes * 60,
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
            **job_environment(profile),
        },
    }


def _systemd_quote(arg: str, *, expand_variables: bool = True) -> str:
    """Quote unit values; only ExecStart interprets dollar signs."""
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    escaped = escaped.replace("%", "%%")
    if expand_variables:
        escaped = escaped.replace("$", "$$")
    return '"' + escaped + '"'


def systemd_units(exe: str, minutes: int, profile: str | None) -> tuple[str, str]:
    args = [exe, *(["--profile", profile] if profile else []), "sync", "--notify", "--quiet"]
    environment = "".join(
        "Environment=" + _systemd_quote(f"{key}={value}", expand_variables=False) + "\n"
        for key, value in job_environment(profile).items()
    )
    service = (
        "[Unit]\nDescription=studip-router sync\n\n"
        f"[Service]\nType=oneshot\n{environment}ExecStart={' '.join(map(_systemd_quote, args))}\n"
    )
    timer = (
        "[Unit]\nDescription=Run studip-router sync periodically\n\n"
        f"[Timer]\nOnBootSec=5min\nOnUnitActiveSec={minutes}min\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return service, timer


def _parse_timer_minutes(timer: Path) -> int | None:
    import re

    try:
        text = timer.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"^\s*OnUnitActiveSec\s*=\s*(\d+)\s*min\b", text, re.MULTILINE)
    if m:
        return int(m.group(1))
    m_hr = re.search(r"^\s*OnUnitActiveSec\s*=\s*(\d+)\s*h(?:r|our|ours)?\b", text, re.MULTILINE)
    if m_hr:
        return int(m_hr.group(1)) * 60
    m_day = re.search(r"^\s*OnUnitActiveSec\s*=\s*(\d+)\s*d(?:ay|ays)?\b", text, re.MULTILINE)
    if m_day:
        return int(m_day.group(1)) * 1440
    return None


def install(minutes: int, profile: str | None = None) -> Path:
    if isinstance(minutes, bool) or minutes < 1:
        raise ValueError("sync interval must be at least one minute")
    exe = executable()
    paths.private_dir(paths.state_dir())  # launchd writes scheduler.log into it
    if sys.platform == "darwin":
        plist = _plist_path(profile)
        plist.parent.mkdir(parents=True, exist_ok=True)
        if plist.exists():
            _launchctl("bootout", f"gui/{os.getuid()}/{label(profile)}", check=False)
        with plist.open("wb") as fh:
            plistlib.dump(launchd_plist(exe, minutes, profile), fh)
        _launchctl("bootstrap", f"gui/{os.getuid()}", str(plist))
        return plist
    if sys.platform.startswith("linux"):
        unit_dir = _systemd_dir()
        unit_dir.mkdir(parents=True, exist_ok=True)
        service, timer = systemd_units(exe, minutes, profile)
        unit = _unit(profile)
        (unit_dir / f"{unit}.service").write_text(service, encoding="utf-8")
        (unit_dir / f"{unit}.timer").write_text(timer, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{unit}.timer"], check=True)
        return unit_dir / f"{unit}.timer"
    raise OSError("scheduling is only supported on macOS (launchd) and Linux (systemd)")


def uninstall(profile: str | None = None) -> bool:
    """Stop and remove the job this tool installed. Returns False if none existed."""
    if sys.platform == "darwin":
        plist = _plist_path(profile)
        if not plist.exists():
            return False
        _launchctl("bootout", f"gui/{os.getuid()}/{label(profile)}", check=False)
        plist.unlink()
        return True
    if not sys.platform.startswith("linux"):
        raise OSError("scheduling is only supported on macOS (launchd) and Linux (systemd)")
    unit_dir = _systemd_dir()
    unit = _unit(profile)
    timer = unit_dir / f"{unit}.timer"
    if not timer.exists():
        return False
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{unit}.timer"], check=False)
    timer.unlink()
    (unit_dir / f"{unit}.service").unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return True


def status(profile: str | None = None) -> ScheduleStatus:
    if sys.platform == "darwin":
        plist = _plist_path(profile)
        if not plist.exists():
            return ScheduleStatus(False, plist, None, False)
        with plist.open("rb") as fh:
            data = plistlib.load(fh)
        result = _launchctl("print", f"gui/{os.getuid()}/{label(profile)}", check=False)
        return ScheduleStatus(
            True, plist, int(data.get("StartInterval", 0)) // 60, result.returncode == 0
        )
    if not sys.platform.startswith("linux"):
        return ScheduleStatus(
            False,
            Path(),
            None,
            False,
            "scheduling is only supported on macOS and Linux",
        )
    timer = _systemd_dir() / f"{_unit(profile)}.timer"
    if not timer.exists():
        return ScheduleStatus(False, timer, None, False)
    interval = _parse_timer_minutes(timer)
    try:
        result = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                f"{_unit(profile)}.timer",
                "--property=LoadState,ActiveState,UnitFileState",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ScheduleStatus(True, timer, interval, False, f"cannot query systemd: {exc}")
    if result.returncode:
        return ScheduleStatus(True, timer, interval, False, "cannot query systemd user manager")
    properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    active = properties.get("ActiveState", "unknown")
    enabled = properties.get("UnitFileState", "unknown")
    running = properties.get("LoadState") == "loaded" and active == "active"
    return ScheduleStatus(True, timer, interval, running, f"timer {active}, {enabled}")


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], check=check, capture_output=True, text=True)


def run_now(profile: str | None = None) -> bool:
    """Kick off the installed job immediately. False if none is installed."""
    if sys.platform == "darwin":
        if not _plist_path(profile).exists():
            return False
        _launchctl("kickstart", f"gui/{os.getuid()}/{label(profile)}")
        return True
    if not sys.platform.startswith("linux"):
        raise OSError("scheduling is only supported on macOS (launchd) and Linux (systemd)")
    timer = _systemd_dir() / f"{_unit(profile)}.timer"
    if not timer.exists():
        return False
    subprocess.run(["systemctl", "--user", "start", f"{_unit(profile)}.service"], check=True)
    return True
