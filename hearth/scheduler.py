"""The nightly run, scheduled with a normal user LaunchAgent.

No root helper, no privileged daemon, and nothing that wakes the Mac: the agent is the plain
per-user kind macOS ships for this, it runs as you, and you can see and remove it yourself
(`~/Library/LaunchAgents/ai.hearth.nightly.plist`). If the Mac is asleep at the scheduled time,
macOS runs the job at the next wake instead.

Sentient OS installs a codesign-verified root LaunchDaemon so it can wake a sleeping Mac at
3 AM. That is the capability Hearth deliberately does not take.
"""

from __future__ import annotations

import getpass
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import agents, config

LABEL = "ai.hearth.nightly"
AGENTS = agents.AGENTS
LOG_DIR = "logs"


def plist_path(home: Path | None = None) -> Path:
    return agents.plist_path(LABEL, home)


def log_path() -> Path:
    return config.data_dir() / LOG_DIR / "nightly.log"


def python_executable() -> str:
    return sys.executable


def build_plist(cfg: config.Config) -> dict:
    """The LaunchAgent definition. Runs `hearth run --scheduled` at the configured time."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")}
    if "HEARTH_HOME" in os.environ:
        env["HEARTH_HOME"] = os.environ["HEARTH_HOME"]
    return {
        "Label": LABEL,
        "ProgramArguments": [python_executable(), "-m", "hearth", "run", "--scheduled"],
        "StartCalendarInterval": {"Hour": cfg.schedule.hour, "Minute": cfg.schedule.minute},
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 5,
        "EnvironmentVariables": env,
        "StandardOutPath": str(log_path()),
        "StandardErrorPath": str(log_path()),
        "WorkingDirectory": str(Path.cwd()),
    }


@dataclass
class Power:
    on_ac: bool
    detail: str


# Runners default to None and are looked up when called (not `runner=subprocess.run`, which is
# fixed at import): a test that swaps subprocess.run must be able to stop every real launchctl.

def power_state(runner=None) -> Power:
    """Whether the Mac is on mains power. Unknown counts as 'yes' so a desktop still runs."""
    if sys.platform != "darwin":
        return Power(True, "not macOS")
    try:
        out = (runner or subprocess.run)(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True,
                     timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return Power(True, "power state unknown")
    if "AC Power" in out:
        return Power(True, "on AC power")
    return Power(False, "on battery")


domain = agents.domain


def install(cfg: config.Config, runner=None, home: Path | None = None) -> Path:
    path = plist_path(home)
    log_path().parent.mkdir(parents=True, exist_ok=True)
    agents.write_plist(path, build_plist(cfg))
    agents.load(path, LABEL, runner)
    return path


def uninstall(runner=None, home: Path | None = None) -> bool:
    path = plist_path(home)
    agents.unload(LABEL, runner)
    if os.path.lexists(path):                  # a link to nothing is removed too
        path.unlink()
        return True
    return False


def reload(runner=None, home: Path | None = None) -> str:
    """Switch the nightly job back on after it was unloaded, from its existing plist: never
    rewritten here (build_plist would take this process's folder and PATH). Returns "loaded"
    (it already was), "reloaded", or "missing" (no plist: `hearth schedule install`). Raises
    RuntimeError when launchd refuses."""
    path = plist_path(home)
    if not os.path.lexists(path):
        return "missing"
    if agents.loaded(LABEL, runner):
        return "loaded"
    result = agents.launchctl(["bootstrap", agents.domain(), str(path)], runner)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or "launchctl refused").strip())
    return "reloaded"


def installed(home: Path | None = None) -> bool:
    return os.path.lexists(plist_path(home))


def start_time(plist: dict | None) -> tuple[int | None, int | None]:
    """The hour and minute a job plist starts at: whole numbers in range, or None (a damaged
    or hand-edited plist, or launchd's list form)."""
    when = (plist or {}).get("StartCalendarInterval")
    if not isinstance(when, dict):
        return None, None

    def clock(value, top):
        return value if type(value) is int and 0 <= value <= top else None
    hour, minute = clock(when.get("Hour"), 23), clock(when.get("Minute"), 59)
    return (hour, minute) if hour is not None and minute is not None else (None, None)


def status(runner=None, home: Path | None = None) -> dict:
    path = plist_path(home)
    if not os.path.lexists(path):
        return {"installed": False, "loaded": False, "path": str(path)}
    hour, minute = start_time(agents.read_plist(path))
    loaded = agents.loaded(LABEL, runner)
    return {
        "installed": True,
        "loaded": loaded,
        "path": str(path),
        "hour": hour,
        "minute": minute,
        "log": str(log_path()),
        "user": getpass.getuser(),
    }
