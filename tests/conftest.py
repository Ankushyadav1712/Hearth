import os
import subprocess
from pathlib import Path

import pytest

# Programs that change the real Mac: the nightly job (launchctl), Reminders, Calendar and Mail
# (osascript), the browser and Finder (open), the clipboard (pbcopy), and a few more that
# Hearth must never run from a test.
REAL_EFFECTS = frozenset({"launchctl", "osascript", "open", "pbcopy", "pbpaste", "shortcuts",
                          "tccutil", "defaults", "killall", "ollama"})


@pytest.fixture(autouse=True)
def hearth_home(tmp_path, monkeypatch):
    """Every test gets its own fake home; nothing touches the real ~/.hearth."""
    monkeypatch.setenv("HEARTH_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def no_real_side_effects(monkeypatch):
    """A test that reaches one of REAL_EFFECTS without its own fake fails, even if the code
    under test swallows the error: an earlier test unloaded the user's real nightly job that
    way. The guard sits on subprocess.Popen, which every subprocess.run goes through, so it
    also catches code holding a reference to subprocess.run taken at import time."""
    real = subprocess.Popen
    attempts: list[str] = []

    def guarded(args, *a, **kw):
        program = args[0] if isinstance(args, (list, tuple)) and args else args
        if isinstance(program, (str, bytes, os.PathLike)):
            name = Path(os.fsdecode(program).split()[0] if kw.get("shell") else
                        os.fsdecode(program)).name
            if name in REAL_EFFECTS:
                attempts.append(name)
                raise AssertionError(f"a test tried to run the real {name}")
        return real(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", guarded)
    yield
    assert not attempts, f"a test tried to run the real {', '.join(sorted(set(attempts)))}"
