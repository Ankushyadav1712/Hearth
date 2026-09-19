"""The test-isolation net itself (tests/conftest.py). Every program here is a harmless stand-in
that only writes a marker file; the real launchctl is never involved."""

import os
import socket
import subprocess
from pathlib import Path

import pytest

import conftest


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


def refused(action) -> None:
    with pytest.raises(PermissionError):
        action()
    conftest._attempts.clear()          # the refusal was the point of this test


@pytest.mark.parametrize("how", [
    "argv", "absolute path", "other case", "executable=", "env", "sh -c", "shell=True",
    "PATH=", "os.system", "posix_spawn",
])
def test_starting_a_real_side_effect_is_refused_however_it_is_done(stand_in, how):
    make, marker = stand_in
    fake = make("LaunchCtl" if how == "other case" else "launchctl")
    ways = {
        "argv": lambda: subprocess.run([str(fake)]),
        "absolute path": lambda: subprocess.run([str(fake.absolute())]),
        "other case": lambda: subprocess.run([str(fake)]),
        "executable=": lambda: subprocess.run(["harmless"], executable=str(fake)),
        "env": lambda: subprocess.run(["/usr/bin/env", str(fake)]),
        "sh -c": lambda: subprocess.run(["/bin/sh", "-c", str(fake)]),
        "shell=True": lambda: subprocess.run(f"cd {fake.parent} && ./launchctl", shell=True),
        "PATH=": lambda: subprocess.run(f"PATH={fake.parent} launchctl", shell=True),
        "os.system": lambda: os.system(str(fake)),
        "posix_spawn": lambda: os.posix_spawn(str(fake), [str(fake)], os.environ),
    }
    refused(ways[how])
    assert not marker.exists()


def test_ordinary_programs_still_run_even_with_such_words_as_arguments(tmp_path):
    """Only what would run is checked: `echo open` runs echo."""
    out = subprocess.run(["/bin/echo", "open", "launchctl"], capture_output=True, text=True)
    assert out.stdout.split() == ["open", "launchctl"]
    assert subprocess.run("echo open | cat", shell=True, capture_output=True).returncode == 0
    assert subprocess.run(["/usr/bin/env", "/bin/echo", "open"],
                          capture_output=True).returncode == 0


@pytest.mark.parametrize("argv, runs", [
    (["/bin/launchctl", "print", "x"], ["launchctl"]),
    (["/usr/bin/env", "A=b", "open", "x"], ["env", "open"]),
    (["nice", "-n", "5", "osascript"], ["nice", "osascript"]),
    (["/bin/zsh", "-lc", "true"], ["zsh"]),
    (["/bin/sh", "-c", "cd /tmp && PATH=/x LaunchCtl list; echo open"],
     ["sh", "cd", "launchctl", "echo"]),
    (["/bin/echo", "open"], ["echo"]),
])
def test_what_would_run(argv, runs):
    assert conftest._run_by(argv) == runs


@pytest.mark.parametrize("address", [("127.0.0.1", conftest.OLLAMA_PORT), ("192.0.2.1", 80)])
def test_real_network_services_are_refused(address):
    """Never the user's Ollama, never the internet (192.0.2.1 is a documentation address)."""
    with socket.socket() as s:
        s.settimeout(1)
        refused(lambda: s.connect(address))


def test_a_local_test_server_is_allowed():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2):
            pass


def test_home_is_the_test_folder(hearth_home):
    assert Path.home() == hearth_home
    assert Path(os.path.expanduser("~")) == hearth_home
