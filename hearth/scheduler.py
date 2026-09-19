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
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config

LABEL = "ai.hearth.nightly"
AGENTS = "Library/LaunchAgents"
LOG_DIR = "logs"


def plist_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / AGENTS / f"{LABEL}.plist"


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


def _launchctl(args: list[str], runner=None) -> subprocess.CompletedProcess:
    return (runner or subprocess.run)(["/bin/launchctl", *args], capture_output=True, text=True,
                                      timeout=20)


def domain() -> str:
    return f"gui/{os.getuid()}"


def install(cfg: config.Config, runner=None, home: Path | None = None) -> Path:
    path = plist_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    log_path().parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(build_plist(cfg)))
    _launchctl(["bootout", f"{domain()}/{LABEL}"], runner)          # ignore "not loaded"
    result = _launchctl(["bootstrap", domain(), str(path)], runner)
    if result.returncode != 0:
        legacy = _launchctl(["load", "-w", str(path)], runner)
        if legacy.returncode != 0:
            raise RuntimeError((result.stderr or legacy.stderr or "launchctl refused").strip())
    return path


def uninstall(runner=None, home: Path | None = None) -> bool:
    path = plist_path(home)
    _launchctl(["bootout", f"{domain()}/{LABEL}"], runner)
    if path.exists():
        path.unlink()
        return True
    return False


def installed(home: Path | None = None) -> bool:
    return plist_path(home).exists()


def status(runner=None, home: Path | None = None) -> dict:
    path = plist_path(home)
    if not path.exists():
        return {"installed": False, "loaded": False, "path": str(path)}
    try:
        data = plistlib.loads(path.read_bytes())
        when = data.get("StartCalendarInterval", {})
    except (OSError, ValueError):
        when = {}
    loaded = _launchctl(["print", f"{domain()}/{LABEL}"], runner).returncode == 0
    return {
        "installed": True,
        "loaded": loaded,
        "path": str(path),
        "hour": when.get("Hour"),
        "minute": when.get("Minute"),
        "log": str(log_path()),
        "user": getpass.getuser(),
    }
