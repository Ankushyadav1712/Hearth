"""Test isolation: no test may change or depend on the real Mac.

An earlier test reached the real `launchctl` and unloaded the user's nightly job on every run,
so the net here is wide:
- every test gets its own HEARTH_HOME and HOME (so Path.home() and ~ point at a temp folder);
- an audit hook, active for the whole session including collection, refuses to start any
  program that changes the Mac (however it's started: subprocess, os.system, posix_spawn,
  exec, via env or sh -c, any letter case) and any network connection other than to a local
  test server (never the user's Ollama on :11434, never the internet);
- an attempt fails the test at teardown even if the code under test swallowed the error.
"""

import os
import re
import shlex
import sys
from pathlib import Path

import pytest

# Programs that change the real Mac: the nightly job (launchctl), Reminders, Calendar and Mail
# (osascript), the browser and Finder (open), the clipboard (pbcopy), and a few more that
# Hearth must never run from a test.
REAL_EFFECTS = frozenset({"launchctl", "osascript", "open", "pbcopy", "pbpaste", "shortcuts",
                          "tccutil", "defaults", "killall", "ollama", "automator", "lsregister",
                          "screencapture", "networksetup", "security"})
OLLAMA_PORT = 11434
LOOPBACK = {"127.0.0.1", "::1", "localhost"}

_attempts: list[str] = []


# Programs that just run another program (whose options come first), and shells whose "-c"
# argument is a command line.
WRAPPERS = frozenset({"env", "nice", "nohup", "time", "sudo", "xargs", "command", "exec",
                      "caffeinate", "arch", "timeout"})
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})


def _text(value) -> str | None:
    if isinstance(value, (bytes, os.PathLike)):
        value = os.fsdecode(value)
    return value if isinstance(value, str) else None


def _name(word: str) -> str:
    return Path(word).name.casefold()


def _programs(argv: list[str]) -> list[str]:
    """What an argument list would run: its first word, or what a wrapper or shell runs.
    Arguments are not programs, so `echo open` runs echo, not open."""
    found: list[str] = []
    i = 0
    while i < len(argv):
        word = argv[i]
        if "=" in word and not word.startswith(("-", "/", ".")):
            i += 1                                  # VAR=value before the program
            continue
        found.append(_name(word))
        if _name(word) in SHELLS:
            if "-c" in argv[i + 1:]:
                j = argv.index("-c", i + 1)
                if j + 1 < len(argv):
                    found += _shell_programs(argv[j + 1])
            elif i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                found.append(_name(argv[i + 1]))    # sh script
            break
        if _name(word) in WRAPPERS:
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if argv[i] in ("-n", "-u", "-c") and _name(word) != "env" else 1
            continue
        break
    return found


def _shell_programs(command: str) -> list[str]:
    """Programs a shell command line would run: the first word of each command in it."""
    found: list[str] = []
    for part in re.split(r"&&|\|\||[;|&\n()`]|\$\(", command):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        found += _programs(words)
    return found


def _run_by(value) -> list[str]:
    """argv as a list, or a command line as a string (shell=True, os.system)."""
    if isinstance(value, (list, tuple)):
        argv = [t for t in (_text(v) for v in value) if t is not None]
        return _programs(argv)
    text = _text(value)
    return _shell_programs(text) if text else []


def _hook(event: str, args: tuple) -> None:
    if event in ("subprocess.Popen", "os.posix_spawn", "os.exec", "os.spawn", "os.system"):
        if event == "subprocess.Popen":
            executable, argv = args[0], args[1]
            names = _run_by(argv) + ([_name(_text(executable))] if _text(executable) else [])
        elif event == "os.system":
            names = _run_by(args[0])
        elif event == "os.spawn":
            names = [_name(_text(args[1]) or "")] + _run_by(args[2])
        else:
            names = [_name(_text(args[0]) or "")] + _run_by(args[1])
        hit = sorted(set(names) & REAL_EFFECTS)
        if hit:
            _attempts.append(hit[0])
            raise PermissionError(f"a test tried to run the real {hit[0]}")
    elif event == "socket.connect":
        address = args[1]
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = str(address[0]), address[1]
            if host not in LOOPBACK or port == OLLAMA_PORT:
                _attempts.append(f"a connection to {host}:{port}")
                raise PermissionError(f"a test tried to connect to {host}:{port}")


def pytest_configure(config):
    # Audit hooks can't be removed, so install once; the hook is harmless outside tests.
    sys.addaudithook(_hook)


@pytest.fixture(autouse=True)
def hearth_home(tmp_path, monkeypatch):
    """Every test gets its own fake home; nothing touches the real ~/.hearth or ~/Library."""
    monkeypatch.setenv("HEARTH_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def no_real_side_effects():
    """Fails the test if it tried anything the audit hook refused, even if the error was
    swallowed by the code under test."""
    _attempts.clear()
    yield
    attempts = sorted(set(_attempts))
    _attempts.clear()
    assert not attempts, f"a test tried to reach the real Mac: {', '.join(attempts)}"
