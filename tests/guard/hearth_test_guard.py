"""The test guard's rules, shared by the pytest process (tests/conftest.py) and every Python it
starts (tests/guard/sitecustomize.py, found through PYTHONPATH).

Refused: starting a program that changes the real Mac in any of the usual ways (argv, a shell
or wrapper command line, os.system, posix_spawn, exec, by name from a child), and any network
use beyond a local test server (never the user's Ollama on :11434, never an internet host).
It catches mistakes; it is not a sandbox against a test deliberately working around it (a name
assembled at run time, perl or awk exec'ing an absolute path, a child Python started with -I).
Each refusal raises PermissionError and is also appended to the file named by
HEARTH_TEST_GUARD_LOG, so a test fails even when the error is swallowed or happens in a child.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

# Programs that change the real Mac: the nightly job (launchctl), Reminders, Calendar and Mail
# (osascript), the browser and Finder (open), the clipboard (pbcopy), the menu-bar app
# (HearthMenu: tests compile it, never run it), and a few more that Hearth must never run from a
# test.
REAL_EFFECTS = frozenset({"launchctl", "osascript", "open", "pbcopy", "pbpaste", "shortcuts",
                          "tccutil", "defaults", "killall", "ollama", "automator", "lsregister",
                          "screencapture", "networksetup", "security", "hearthmenu"})
# Programs that run other programs; for these, every word of the command line is checked.
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"})
WRAPPERS = frozenset({"env", "nice", "nohup", "time", "sudo", "xargs", "command", "exec",
                      "caffeinate", "arch", "timeout", "script", "eval"})
OLLAMA_PORT = 11434
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
LOG_ENV = "HEARTH_TEST_GUARD_LOG"


def _text(value) -> str | None:
    if isinstance(value, (bytes, os.PathLike)):
        value = os.fsdecode(value)
    return value if isinstance(value, str) else None


def _words(text: str) -> list[str]:
    """Every word of a command line, as a casefolded basename (operators split off)."""
    text = re.sub(r"[;&|(){}`!<>]|\$\(", " ", text)
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    return [Path(p.rsplit("=", 1)[-1]).name.casefold() for p in parts if p]


def refused(program, argv) -> str | None:
    """The side-effecting program this would run, or None. A plain program is judged by its
    own name (`echo open` runs echo); a shell or wrapper by every word it's given."""
    items = [t for t in (_text(a) for a in (argv if isinstance(argv, (list, tuple)) else [argv]))
             if t is not None]
    first = _text(program) or (items[0] if items else "")
    if not isinstance(argv, (list, tuple)):             # a command line: shell=True, os.system
        words = [w for item in items for w in _words(item)]
    else:
        name = Path(first).name.casefold() if first else ""
        words = [name]
        if items and (name in SHELLS or name in WRAPPERS
                      or Path(items[0]).name.casefold() in SHELLS | WRAPPERS):
            words += [w for item in items for w in _words(item)]
        elif items:
            words.append(Path(items[0]).name.casefold())
    hit = sorted(set(words) & REAL_EFFECTS)
    return hit[0] if hit else None


def _record(what: str) -> None:
    log = os.environ.get(LOG_ENV)
    if log:
        try:
            with open(log, "a") as f:
                f.write(what + "\n")
        except OSError:
            pass


def hook(event: str, args: tuple) -> None:
    what = None
    if event == "subprocess.Popen":
        what = refused(args[0], args[1])
    elif event == "os.system":
        what = refused(None, args[0])
    elif event in ("os.posix_spawn", "os.exec"):
        what = refused(args[0], args[1])
    elif event == "os.spawn":
        what = refused(args[1], args[2])
    if what:
        what = f"run the real {what}"
    elif event in ("socket.connect", "socket.sendto"):
        address = args[1]
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = str(address[0]), address[1]
            if host not in LOOPBACK or port == OLLAMA_PORT:
                what = f"connect to {host}:{port}"
    elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex"):
        host = _text(args[0]) if args else None
        if host and host.casefold() not in LOOPBACK:
            what = f"look up {host}"
    if what:
        _record(what)
        raise PermissionError(f"a test tried to {what}")


def install() -> None:
    sys.addaudithook(hook)
