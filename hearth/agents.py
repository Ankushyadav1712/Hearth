"""Per-user LaunchAgents: writing their plists and asking launchd to load, unload or start them.

Shared by the nightly job (scheduler.py) and the menu-bar app (menubar.py). Only ever the user's
own `gui/<uid>` domain and ~/Library/LaunchAgents: no LaunchDaemons, no root.
"""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import tempfile
from pathlib import Path

LAUNCHCTL = "/bin/launchctl"
AGENTS = "Library/LaunchAgents"


# Runners default to None and are looked up when called (not `runner=subprocess.run`, which is
# fixed at import): a test that swaps subprocess.run must be able to stop every real launchctl.

def launchctl(args: list[str], runner=None) -> subprocess.CompletedProcess:
    """launchctl's answer. One that doesn't come within 20 s counts as a refusal (status 124),
    like any other: callers report it instead of stopping half-way."""
    try:
        return (runner or subprocess.run)([LAUNCHCTL, *args], capture_output=True, text=True,
                                          timeout=20)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([LAUNCHCTL, *args], 124, "",
                                           "launchctl didn't answer in time")


def domain() -> str:
    return f"gui/{os.getuid()}"


def agents_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / AGENTS


def plist_path(label: str, home: Path | None = None) -> Path:
    return agents_dir(home) / f"{label}.plist"


def write_plist(path: Path, data: dict) -> None:
    """Replace the plist atomically, readable by launchd (0644, like any LaunchAgent)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(plistlib.dumps(data, sort_keys=True))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_plist(path: Path, limit: int = 1 << 20) -> dict | None:
    """A plist's contents, or None if it isn't a small regular file holding a dictionary:
    missing, damaged, too deep, a pipe (which would hang a plain read), anything odd."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        with os.fdopen(os.dup(fd), "rb") as f:
            data = plistlib.loads(f.read(limit + 1))
    except Exception:  # noqa: BLE001 - damaged in any way (ExpatError, RecursionError...)
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else None


def load(path: Path, label: str, runner=None) -> None:
    """(Re)load the agent from its plist: bootout, then bootstrap, with the older `load -w` as a
    fallback. Raises RuntimeError with launchctl's words when neither works."""
    launchctl(["bootout", f"{domain()}/{label}"], runner)          # ignore "not loaded"
    result = launchctl(["bootstrap", domain(), str(path)], runner)
    if result.returncode != 0:
        legacy = launchctl(["load", "-w", str(path)], runner)
        if legacy.returncode != 0:
            raise RuntimeError((result.stderr or legacy.stderr or "launchctl refused").strip())


def unload(label: str, runner=None) -> None:
    """Stop and unload the agent; "not loaded" is fine."""
    launchctl(["bootout", f"{domain()}/{label}"], runner)


def loaded(label: str, runner=None) -> bool:
    return launchctl(["print", f"{domain()}/{label}"], runner).returncode == 0


def kickstart(label: str, runner=None) -> bool:
    """Start a loaded agent now (it's left alone if it's already running)."""
    return launchctl(["kickstart", f"{domain()}/{label}"], runner).returncode == 0
