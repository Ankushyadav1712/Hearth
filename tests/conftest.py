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

import importlib.util
import marshal
import os
import sys
from pathlib import Path
from types import CodeType

import pytest

GUARD_DIR = Path(__file__).with_name("guard")
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GUARD_DIR))
import hearth_test_guard as guard  # noqa: E402

PROXY_VARS = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
              "all_proxy")
KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "HEARTH_CLOUD_API_KEY")


def same_code(a, b) -> bool:
    """Is this the same compiled code? Compared piece by piece, because the bytes a code
    object is stored as depend on the run that stored it (a set constant is written in the
    order its members happened to hash in)."""
    if isinstance(a, CodeType) or isinstance(b, CodeType):
        return (isinstance(a, CodeType) and isinstance(b, CodeType)
                and a.co_code == b.co_code and a.co_name == b.co_name
                and a.co_names == b.co_names and a.co_varnames == b.co_varnames
                and a.co_flags == b.co_flags and same_code(a.co_consts, b.co_consts))
    if isinstance(a, tuple) and isinstance(b, tuple):
        return len(a) == len(b) and all(same_code(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def would_be_used(cached: bytes, source: Path) -> bool:
    """Would Python run this .pyc as it stands, rather than compiling the file again?

    It would if the timestamp and size recorded in it still match the file (an ordinary edit
    changes both, so the usual stale cache is simply thrown away), or if the cache says the
    source's hash is not to be checked.
    """
    if cached[:4] != importlib.util.MAGIC_NUMBER:
        return False                            # another Python's cache: this run won't use it
    hash_based, checked = bool(cached[4] & 0b1), bool(cached[4] & 0b10)
    if hash_based:
        return not checked                      # checked: Python compares the hash itself
    stat = source.stat()
    return cached[8:16] == (int(stat.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little") \
        + (stat.st_size & 0xFFFFFFFF).to_bytes(4, "little")


def stale_bytecode(folders=("hearth", "tests")):
    """Files whose cached bytecode would be run although it is no longer the file's own code.

    Python reuses a .pyc while the source's timestamp and size still match the ones recorded in
    it, so a change that keeps both (one word swapped for another of the same length, say)
    leaves the old bytecode in place: the tests would then check code that is in no file.
    """
    wrong = []
    for folder in folders:
        for source in sorted((REPO / folder).rglob("*.py")):
            cached = Path(importlib.util.cache_from_source(str(source)))
            if not cached.exists():
                continue
            try:
                raw = cached.read_bytes()
                if not would_be_used(raw, source):
                    continue
                # Compiled the way importlib compiles it, so only a stale cache differs.
                fresh = compile(source.read_bytes(), str(source), "exec", dont_inherit=True)
                same = same_code(marshal.loads(raw[16:]), fresh)
            except Exception:
                same = False                    # unreadable cache: don't trust it either
            if not same:
                wrong.append(source.relative_to(REPO))
    return wrong


def pytest_configure(config):
    # Audit hooks can't be removed, so install once; outside tests it only ever refuses the
    # programs and connections listed in the guard.
    guard.install()
    # Before anything is imported: a run against stale bytecode can pass while the code in the
    # files is broken, which is the one failure a test suite must never have.
    if wrong := stale_bytecode():
        raise pytest.UsageError(
            "cached bytecode no longer matches the source, so this run would not be testing "
            "the files as they are: " + ", ".join(str(p) for p in wrong)
            + "\nRemove the caches and run again: "
            "find . -name __pycache__ -type d -not -path './.venv/*' -exec rm -rf {} +")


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
