"""Test isolation: no test may change or depend on the real Mac.

An earlier test reached the real `launchctl` and unloaded the user's nightly job on every run,
so the net here is wide (the rules are in tests/guard/hearth_test_guard.py):
- every test gets its own HEARTH_HOME and HOME, so Path.home() and ~ point at a temp folder;
- an audit hook, installed when pytest starts (so collection is covered), refuses to start a
  program that changes the Mac in any of the usual ways, and any network use beyond a local
  test server (never the user's Ollama on :11434, never an internet host or DNS lookup). It
  catches mistakes; it isn't a sandbox against a test deliberately working around it;
- Pythons a test starts get the same hook (tests/guard/sitecustomize.py via PYTHONPATH), and
  any other program that runs `launchctl`, `open`, ... by name finds a stand-in first on PATH
  that only records the attempt;
- proxy settings and cloud API keys are cleared;
- an attempt fails the test at teardown even if the error was swallowed or happened in a child.
"""

import os
import sys
from pathlib import Path

import pytest

GUARD_DIR = Path(__file__).with_name("guard")
sys.path.insert(0, str(GUARD_DIR))
import hearth_test_guard as guard  # noqa: E402

PROXY_VARS = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
              "all_proxy")
KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "HEARTH_CLOUD_API_KEY")


def pytest_configure(config):
    # Audit hooks can't be removed, so install once; outside tests it only ever refuses the
    # programs and connections listed in the guard.
    guard.install()


@pytest.fixture(autouse=True)
def hearth_home(tmp_path, monkeypatch):
    """Every test gets its own fake home; nothing touches the real ~/.hearth or ~/Library."""
    monkeypatch.setenv("HEARTH_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def no_real_side_effects(tmp_path_factory, monkeypatch):
    """Fails the test if anything it did, or any process it started, tried what the guard
    refuses."""
    folder = tmp_path_factory.mktemp("guard")
    log = folder / "attempts"
    stand_ins = folder / "bin"
    stand_ins.mkdir()
    for name in guard.REAL_EFFECTS:
        script = stand_ins / name
        script.write_text(f'#!/bin/sh\necho "run {name} (by name, from a child)" >> "{log}"\n'
                          "exit 1\n")
        script.chmod(0o755)
    monkeypatch.setenv(guard.LOG_ENV, str(log))
    monkeypatch.setenv("PATH", f"{stand_ins}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        [str(GUARD_DIR), *filter(None, [os.environ.get("PYTHONPATH")])]))
    for var in PROXY_VARS + KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    yield
    attempts = sorted(set(log.read_text().splitlines())) if log.exists() else []
    assert not attempts, f"a test tried to reach the real Mac: {'; '.join(attempts)}"
