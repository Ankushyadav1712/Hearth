"""The test-isolation net itself (tests/conftest.py, tests/guard/). Every program here is a
harmless stand-in that only writes a marker file; the real launchctl is never involved."""

import ast
import importlib.util
import marshal
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import conftest
import hearth_test_guard as guard


def forget_attempts():
    """The refusal was the point of the test: don't fail it at teardown."""
    Path(os.environ[guard.LOG_ENV]).write_text("")


def refused(action) -> None:
    with pytest.raises(PermissionError):
        action()
    forget_attempts()


@pytest.fixture
def stand_in(tmp_path):
    """A script named like a real side effect, which would leave a marker if it ever ran."""
    marker = tmp_path / "ran"
    folder = tmp_path / "bin"
    folder.mkdir()

    def make(name="launchctl"):
        script = folder / name
        script.write_text(f"#!/bin/sh\ntouch {marker}\n")
        script.chmod(0o700)
        return script
    return make, marker


@pytest.mark.parametrize("how", [
    "argv", "other case", "executable=", "env", "env -u", "timeout", "sh -c", "zsh -lc",
    "sh -ec", "bash -c --", "if/then", "braces", "eval", "variable", "shell=True", "PATH=",
    "os.system", "posix_spawn",
])
def test_starting_a_real_side_effect_is_refused_however_it_is_done(stand_in, how):
    make, marker = stand_in
    fake = make("LaunchCtl" if how == "other case" else "launchctl")
    f = str(fake)
    ways = {
        "argv": lambda: subprocess.run([f]),
        "other case": lambda: subprocess.run([f]),
        "executable=": lambda: subprocess.run(["harmless"], executable=f),
        "env": lambda: subprocess.run(["/usr/bin/env", f]),
        "env -u": lambda: subprocess.run(["/usr/bin/env", "-u", "FOO", f]),
        "timeout": lambda: subprocess.run(["timeout", "5", f]),
        "sh -c": lambda: subprocess.run(["/bin/sh", "-c", f]),
        "zsh -lc": lambda: subprocess.run(["/bin/zsh", "-lc", f"{f} bootout x"]),
        "sh -ec": lambda: subprocess.run(["/bin/sh", "-ec", f]),
        "bash -c --": lambda: subprocess.run(["/bin/bash", "-c", "--", f]),
        "if/then": lambda: subprocess.run(f"if true; then {f}; fi", shell=True),
        "braces": lambda: subprocess.run(f"{{ {f}; }}", shell=True),
        "eval": lambda: subprocess.run(f"eval {f}", shell=True),
        "variable": lambda: subprocess.run(f"L={f}; $L", shell=True),
        "shell=True": lambda: subprocess.run(f"cd {fake.parent} && ./launchctl", shell=True),
        "PATH=": lambda: subprocess.run(f"PATH={fake.parent} launchctl", shell=True),
        "os.system": lambda: os.system(f),
        "posix_spawn": lambda: os.posix_spawn(f, [f], os.environ),
    }
    refused(ways[how])
    assert not marker.exists()


def test_a_child_python_gets_the_same_guard(stand_in):
    make, marker = stand_in
    fake = make()
    out = subprocess.run([sys.executable, "-c", "import subprocess, sys; "
                          "subprocess.run([sys.argv[1]])", str(fake)], capture_output=True,
                         text=True)
    assert out.returncode != 0 and "PermissionError" in out.stderr
    assert not marker.exists()
    assert "run the real launchctl" in Path(os.environ[guard.LOG_ENV]).read_text()
    forget_attempts()


def test_a_script_that_runs_a_side_effect_by_name_finds_a_stand_in(tmp_path):
    script = tmp_path / "helper.sh"
    script.write_text("#!/bin/sh\nlaunchctl bootout gui/501/ai.hearth.nightly\n")
    script.chmod(0o700)
    assert subprocess.run([str(script)]).returncode != 0
    assert "run launchctl (by name" in Path(os.environ[guard.LOG_ENV]).read_text()
    forget_attempts()


def test_ordinary_programs_still_run_even_with_such_words_as_arguments():
    """Only what would run is checked: `echo open` runs echo."""
    out = subprocess.run(["/bin/echo", "open", "launchctl"], capture_output=True, text=True)
    assert out.stdout.split() == ["open", "launchctl"]
    assert subprocess.run(["/usr/bin/env", "true"]).returncode == 0
    assert subprocess.run("echo hello | cat", shell=True, capture_output=True).returncode == 0


@pytest.mark.parametrize("program, argv, expected", [
    (None, ["/bin/launchctl", "print", "x"], "launchctl"),
    (None, ["/bin/echo", "open"], None),
    (None, ["/usr/bin/env", "A=b", "open", "x"], "open"),
    (None, ["nice", "-n", "5", "osascript"], "osascript"),
    (None, ["/bin/zsh", "-lc", "true"], None),
    (None, "cd /tmp && PATH=/x LaunchCtl list; echo hi", "launchctl"),
    ("/usr/bin/pbcopy", ["copy"], "pbcopy"),
    (None, ["/x/.hearth/app/Hearth.app/Contents/MacOS/HearthMenu"], "hearthmenu"),
])
def test_what_is_refused(program, argv, expected):
    assert guard.refused(program, argv) == expected


@pytest.mark.parametrize("address", [("127.0.0.1", guard.OLLAMA_PORT), ("192.0.2.1", 80)])
def test_real_network_services_are_refused(address):
    """Never the user's Ollama, never the internet (192.0.2.1 is a documentation address)."""
    with socket.socket() as s:
        s.settimeout(1)
        refused(lambda: s.connect(address))


def test_internet_host_lookups_are_refused():
    refused(lambda: socket.getaddrinfo("api.anthropic.com", 443))


def test_a_local_test_server_is_allowed():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2):
            pass


def test_home_proxies_and_keys_are_the_tests_own(hearth_home):
    assert Path.home() == hearth_home
    assert Path(os.path.expanduser("~")) == hearth_home
    assert not any(os.environ.get(v) for v in ("HTTPS_PROXY", "ALL_PROXY", "ANTHROPIC_API_KEY"))
    assert os.environ["NO_PROXY"] == "*"


NEW = "def check(x):\n    assert x == 'new'\n"
OLD = "def check(x):\n    assert x == 'old'\n"          # the same length, so the same size


def cache_from(module: Path, cached: Path, rewritten: bool) -> None:
    """Compile the file into `cached` the way Python does, or the way pytest does for a test
    file (assertions rewritten), and record the timestamp in it as both of them do."""
    source = module.read_bytes()
    if rewritten:
        from _pytest.assertion import rewrite

        tree = ast.parse(source, filename=str(module))
        rewrite.rewrite_asserts(tree, source, str(module), None)
        code = compile(tree, str(module), "exec", dont_inherit=True)
    else:
        code = compile(source, str(module), "exec", dont_inherit=True)
    stat = module.stat()
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(importlib.util.MAGIC_NUMBER + bytes(4)
                       + (int(stat.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
                       + (stat.st_size & 0xFFFFFFFF).to_bytes(4, "little")
                       + marshal.dumps(code))


@pytest.mark.parametrize("rewritten", [False, True], ids=["python's cache", "pytest's cache"])
def test_bytecode_left_over_from_other_code_stops_the_run(rewritten, tmp_path, monkeypatch):
    """A .pyc is reused while the source's timestamp and size still match it, so a change that
    keeps both would otherwise be tested through the old bytecode (it happened here: one word
    swapped for another of the same length). pytest keeps its own cache of every test file,
    under its own name, so both have to be looked at."""
    package = tmp_path / "pretend"
    package.mkdir()
    module = package / "test_thing.py"
    module.write_text(NEW)
    monkeypatch.setattr(conftest, "REPO", tmp_path)
    assert conftest.stale_bytecode(["pretend"]) == []      # no cache yet: nothing to disagree

    name = f"test_thing.{conftest.PYTEST_TAG}.pyc" if rewritten else "test_thing.cpython-%d%d.pyc" \
        % sys.version_info[:2]
    cached = package / "__pycache__" / name
    module.write_text(OLD)
    cache_from(module, cached, rewritten)
    stamp = module.stat().st_mtime                          # what the cache says the file was
    module.write_text(NEW)                                  # changed, but not in any way the
    os.utime(module, (stamp, stamp))                        # cache is checked against
    assert conftest.stale_bytecode(["pretend"]) == [cached.relative_to(tmp_path)]

    cache_from(module, cached, rewritten)                   # the file's own code: nothing to say
    assert conftest.stale_bytecode(["pretend"]) == []

    # An ordinary edit changes the timestamp, so the cache is thrown away by whoever wrote it
    # and the run goes ahead: only a cache that would still be used is worth stopping for.
    module.write_text("def check(x):\n    assert x == 'newer and longer'\n")
    assert conftest.stale_bytecode(["pretend"]) == []
