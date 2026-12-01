"""Locations of config, state and log files.

A *profile* selects a separate config and state (e.g. a second university).
The default profile uses ``config.toml`` / ``state.sqlite``; profile ``x`` uses
``profiles/x.toml`` / ``state-x.sqlite``. Environment variables override
everything (used by tests and the scheduler).
"""

from __future__ import annotations

import contextlib
import os
import re
from pathlib import Path

import platformdirs

APP_NAME = "studip-router"
_PROFILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_profile: str | None = None


def _validate_profile(name: str, source: str) -> None:
    if not _PROFILE_RE.match(name):
        raise ValueError(f"{source} may contain letters, digits, '-' and '_' only")
    if name.casefold() == "default":
        raise ValueError(f"{source} cannot be 'default' (reserved for the unnamed default profile)")


def set_profile(name: str | None) -> None:
    global _profile
    if name is not None:
        _validate_profile(name, "profile names")
    _profile = name or None


def profile() -> str | None:
    if _profile:
        return _profile
    name = os.environ.get("STUDIP_ROUTER_PROFILE") or None
    if name is not None:
        _validate_profile(name, "STUDIP_ROUTER_PROFILE")
    return name


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or (
        "~/.config" if os.name != "nt" else platformdirs.user_config_dir()
    )
    # ~/.config on macOS too: Application Support is awkward to edit from a shell.
    return Path(base).expanduser() / APP_NAME


def config_file_for(name: str | None = None) -> Path:
    """Config path for an explicit profile (or the active profile when ``name`` is None)."""
    if env := os.environ.get("STUDIP_ROUTER_CONFIG"):
        return Path(env).expanduser()
    resolved = name if name is not None else profile()
    return config_dir() / ("config.toml" if not resolved else f"profiles/{resolved}.toml")


def config_file() -> Path:
    return config_file_for(None)


def list_profiles() -> list[str]:
    folder = config_dir() / "profiles"
    return sorted(p.stem for p in folder.glob("*.toml")) if folder.is_dir() else []


def state_dir() -> Path:
    if env := os.environ.get("STUDIP_ROUTER_STATE_DIR"):
        return Path(env).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or (
        "~/.local/state" if os.name != "nt" else platformdirs.user_state_dir()
    )
    return Path(base).expanduser() / APP_NAME


def state_db() -> Path:
    name = profile()
    return state_dir() / ("state.sqlite" if not name else f"state-{name}.sqlite")


def log_file() -> Path:
    return state_dir() / "studip-router.log"


def lock_file() -> Path:
    return state_dir() / f"{profile() or 'default'}.lock"


def auth_pause_file() -> Path:
    """Exists while auto-sync is paused after a failed login."""
    return state_dir() / f"{profile() or 'default'}.auth-paused"


def semester_kept_file() -> Path:
    """Ended courses the user chose to keep syncing in a semester change."""
    return state_dir() / f"{profile() or 'default'}.semester-kept.json"


def seen_version_file() -> Path:
    """The version that last ran in the foreground (UI, or ``studip sync`` by hand)."""
    return state_dir() / f"{profile() or 'default'}.seen-version"


def update_hold_file() -> Path:
    """Exists while auto-sync waits for a look at the changes of an update."""
    return state_dir() / f"{profile() or 'default'}.update-hold"


def version_check_file() -> Path:
    """Result of the opt-in check for a newer release (shared by all profiles)."""
    return state_dir() / "version-check.json"


def private_dir(path: Path) -> Path:
    """Create ``path`` readable only by the user (state, log: course names, paths)."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
    return path


def private_file(path: Path) -> None:
    """Make an existing file readable only by the user (best effort)."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
