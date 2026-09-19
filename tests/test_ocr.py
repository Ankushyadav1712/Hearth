import hashlib
import json
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from hearth import config, ocr
from hearth.ocr import OcrEngine, OcrResult, OcrUnavailable

# --- fakes ----------------------------------------------------------------------------------


def done(args, code=0, out=b"", err=b""):
    return subprocess.CompletedProcess(args, code, out, err)


def line(index, **fields):
    return (json.dumps({"index": index, **fields}) + "\n").encode()


class FakeRunner:
    """Stands in for xcode-select, swiftc and the helper, and records every call.

    The fake helper "reads" an image by returning the file's own contents as its text, except
    files whose contents start with CRASH (the helper dies there) or HANG (it's stuck there
    until the timeout).
    """

    def __init__(self, tools_rc=0, compile_rc=0, compile_stderr="", launch_rc=0):
        self.calls = []
        self.tools_rc = tools_rc
        self.compile_rc = compile_rc
        self.compile_stderr = compile_stderr
        self.launch_rc = launch_rc

    def __call__(self, args, **kw):
        assert isinstance(args, list) and all(isinstance(a, str) for a in args)
        assert "shell" not in kw and kw.get("timeout")
        self.calls.append((args, kw))
        if args[0] == ocr.XCODE_SELECT:
            return done(args, self.tools_rc, "/Library/Developer/CommandLineTools\n", "")
        if args[0] == ocr.SWIFTC:
            if self.compile_rc == 0:
                Path(args[args.index("-o") + 1]).write_bytes(b"\xcf\xfa\xed\xfe helper")
            return done(args, self.compile_rc, "", self.compile_stderr)
        if len(args) == 1:
            return done(args, self.launch_rc)
        return self.helper(args, args[2:], kw)

    def helper(self, args, paths, kw):
        assert args[1] == "--"
        out = b""
        for i, p in enumerate(paths):
            body = Path(p).read_text()
            if body.startswith("CRASH"):
                return done(args, -11, out)
            if body.startswith("HANG"):
                raise subprocess.TimeoutExpired(args, kw["timeout"], output=out)
            out += line(i, text=body, confidence=0.9)
        return done(args, 0, out)

    def runs(self):
        """Helper runs with images (not the launch check)."""
        return [a for a, _ in self.calls if a[0] not in (ocr.XCODE_SELECT, ocr.SWIFTC)
                and len(a) > 1]

    def compiles(self):
        return [a for a, _ in self.calls if a[0] == ocr.SWIFTC]


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """Pretend to be a Mac with the Command Line Tools installed."""
    monkeypatch.setattr(ocr.sys, "platform", "darwin")
    swiftc = tmp_path / "swiftc"
    swiftc.write_text("")
    monkeypatch.setattr(ocr, "SWIFTC", str(swiftc))
    return tmp_path


@pytest.fixture
def runner(mac):
    return FakeRunner()


@pytest.fixture
def engine(mac, runner):
    return OcrEngine(cache_dir=mac / "bin", runner=runner)


def images(folder: Path, *bodies: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, body in enumerate(bodies):
        p = folder / f"img{i}.png"
        p.write_text(body)
        paths.append(p)
    return paths


# --- building the helper --------------------------------------------------------------------

def test_source_is_in_the_repo():
    text = ocr.SOURCE.read_text()
    assert "VNRecognizeTextRequest" in text and "CGImageSource" in text
    assert "URLSession" not in text and "Process(" not in text   # no network, no subprocesses
    assert "IOPOL_MATERIALIZE_DATALESS_FILES_OFF" in text          # never fetches from iCloud


def test_builds_once_into_a_private_cache(engine, runner, mac):
    assert engine.available() == (True, "Apple Vision text recognition")
    binary = engine.binary_path()
    assert binary.parent == mac / "bin"
    assert binary.name == "hearth-ocr-" + hashlib.sha256(ocr.SOURCE.read_bytes()).hexdigest()[:12]
    assert stat.S_IMODE(binary.stat().st_mode) == 0o700
    assert stat.S_IMODE(binary.parent.stat().st_mode) == 0o700
    [compile_args] = runner.compiles()
    assert compile_args[0] == ocr.SWIFTC and "-O" in compile_args
    assert compile_args[-1] == str(ocr.SOURCE)
    assert compile_args[compile_args.index("-o") + 1] != str(binary)    # built aside, then moved
    assert [p.name for p in binary.parent.iterdir()] == [binary.name]  # no temp files left

    # A second engine (the next run) reuses the build.
    again = FakeRunner()
    assert OcrEngine(cache_dir=mac / "bin", runner=again).available()[0]
    assert again.compiles() == []


def test_default_cache_is_under_the_data_dir(mac, runner, hearth_home):
    engine = OcrEngine(runner=runner)
    assert engine.available()[0]
    assert engine.binary_path().parent == config.data_dir() / "bin"
    assert stat.S_IMODE(config.data_dir().stat().st_mode) == 0o700


def test_availability_is_checked_once(engine, runner):
    engine.available()
    engine.available()
    assert len(runner.compiles()) == 1
    assert len([a for a, _ in runner.calls if len(a) == 1]) == 1       # one launch check


def test_not_macos(engine, runner, monkeypatch):
    monkeypatch.setattr(ocr.sys, "platform", "linux")
    assert engine.available() == (False, "text recognition needs macOS")
    assert runner.calls == []
    with pytest.raises(OcrUnavailable, match="needs macOS"):
        engine.recognize([Path("/tmp/x.png")])


def test_no_swift_compiler(engine, runner, monkeypatch, mac):
    monkeypatch.setattr(ocr, "SWIFTC", str(mac / "missing-swiftc"))
    ok, why = engine.available()
    assert not ok and "xcode-select --install" in why
    assert runner.calls == []


def test_command_line_tools_not_installed(mac):
    """The swiftc stub would pop up an installer; xcode-select is asked first."""
    runner = FakeRunner(tools_rc=2)
    ok, why = OcrEngine(cache_dir=mac / "bin", runner=runner).available()
    assert not ok and "Command Line Tools" in why
    assert runner.compiles() == []


def test_compile_error_is_short_and_leaves_nothing_behind(mac):
    stderr = ("/Users/x/hearth/native/ocr.swift:12:5: error: cannot find 'VNFoo' in scope "
              + "x" * 500 + "\n  VNFoo()\n  ^\n/other: error: second\n")
    runner = FakeRunner(compile_rc=1, compile_stderr=stderr)
    engine = OcrEngine(cache_dir=mac / "bin", runner=runner)
    ok, why = engine.available()
    assert not ok
    assert why.startswith("couldn't build the OCR helper: cannot find 'VNFoo' in scope")
    assert "/Users/x" not in why and "second" not in why and len(why) < 220
    assert list((mac / "bin").iterdir()) == []
    # The failure is remembered: no second compile in the same run.
    assert engine.available() == (False, why)
    assert len(runner.compiles()) == 1
    with pytest.raises(OcrUnavailable, match="couldn't build"):
        engine.recognize([mac / "a.png"])


def test_compiler_timeout(mac):
    def runner(args, **kw):
        if args[0] == ocr.SWIFTC:
            raise subprocess.TimeoutExpired(args, kw["timeout"])
        return done(args)
    ok, why = OcrEngine(cache_dir=mac / "bin", runner=runner).available()
    assert not ok and "timed out" in why
    assert list((mac / "bin").iterdir()) == []


def test_unwritable_cache(mac, runner):
    blocked = mac / "file-not-dir"
    blocked.write_text("")
    ok, why = OcrEngine(cache_dir=blocked / "bin", runner=runner).available()
    assert not ok and why.startswith("couldn't create") and "Error" in why
    assert runner.compiles() == []


def test_missing_source(engine, monkeypatch, mac):
    monkeypatch.setattr(engine, "source", mac / "nowhere.swift")
    ok, why = engine.available()
    assert not ok and "source is missing" in why


def test_new_source_rebuilds_and_removes_the_old_helper(mac, runner):
    src = mac / "ocr.swift"
    src.write_text("// v1\n")
    first = OcrEngine(cache_dir=mac / "bin", runner=runner)
    first.source = src
    assert first.available()[0]
    old = first.binary_path()
    unrelated = mac / "bin" / "hearth-ocr-notes.txt"
    unrelated.write_text("keep me")

    src.write_text("// v2\n")
    second = OcrEngine(cache_dir=mac / "bin", runner=runner)
    second.source = src
    assert second.available()[0]
    assert second.binary_path() != old
    assert second.binary_path().exists() and not old.exists() and unrelated.exists()
    assert len(runner.compiles()) == 2


def test_broken_cached_helper_is_rebuilt(engine, mac):
    assert engine.available()[0]
    runner = FakeRunner()
    calls = {"n": 0}

    def flaky(args, **kw):              # the old build won't start, the fresh one does
        if len(args) == 1:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(8, "Exec format error")
        return runner(args, **kw)

    fresh = OcrEngine(cache_dir=mac / "bin", runner=flaky)
    assert fresh.available()[0]
    assert len(runner.compiles()) == 1


def test_helper_that_never_starts(mac):
    runner = FakeRunner(launch_rc=1)
    ok, why = OcrEngine(cache_dir=mac / "bin", runner=runner).available()
    assert not ok and "doesn't start" in why


# --- reading images -------------------------------------------------------------------------

def test_nothing_to_read_builds_nothing(engine, runner):
    assert engine.recognize([]) == {}
    assert runner.calls == []


def test_results_map_back_to_paths(engine, runner, tmp_path):
    paths = images(tmp_path / "pics", "first", "second", "  third  \n")
    got = engine.recognize(paths)
    assert got == {paths[0]: OcrResult("first", 0.9), paths[1]: OcrResult("second", 0.9),
                   paths[2]: OcrResult("third", 0.9)}
    [args] = runner.runs()
    assert args[1] == "--" and args[2:] == [str(p) for p in paths]


def test_awkward_names_are_passed_verbatim(engine, runner, tmp_path, monkeypatch):
    folder = tmp_path / "odd; $(rm -rf ~) `x`"
    folder.mkdir()
    names = ["-rf.png", "a b\nc.png", "'quote\".png", "ünï çødé.heic"]
    paths = []
    for n in names:
        (folder / n).write_text(n)
        paths.append(folder / n)
    monkeypatch.chdir(folder)
    relative = [Path(n) for n in names]
    got = engine.recognize(relative)
    assert [got[p].text for p in relative] == names
    [args] = runner.runs()
    assert args[2:] == [str(p) for p in paths]             # absolute: never look like options


def test_missing_files_are_not_sent(engine, runner, tmp_path):
    [real] = images(tmp_path, "hello")
    gone = tmp_path / "gone.png"
    folder = tmp_path / "folder.png"
    folder.mkdir()
    got = engine.recognize([gone, real, folder])
    assert got[gone] == OcrResult("", 0.0, "missing")
    assert got[folder] == OcrResult("", 0.0, "missing")
    assert got[real].text == "hello"
    [args] = runner.runs()
    assert args[2:] == [str(real)]


def test_icloud_placeholders_are_never_opened(engine, runner, tmp_path, monkeypatch):
    """Opening a file iCloud has moved off the Mac would download it. A real (harmless) user
    flag stands in for SF_DATALESS, which only iCloud itself can set."""
    local, placeholder = images(tmp_path, "here", "in iCloud")
    os.chflags(placeholder, stat.UF_NODUMP)
    monkeypatch.setattr(ocr, "SF_DATALESS", stat.UF_NODUMP)
    got = engine.recognize([local, placeholder])
    assert got[placeholder] == OcrResult("", 0.0, "not_downloaded")
    assert got[local].text == "here"
    [args] = runner.runs()
    assert args[2:] == [str(local)]


def test_unstattable_files_are_not_sent(engine, runner, tmp_path):
    [p] = images(tmp_path / "locked", "secret")
    (tmp_path / "locked").chmod(0)
    try:
        got = engine.recognize([p])
    finally:
        (tmp_path / "locked").chmod(0o700)
    assert got == {p: OcrResult("", 0.0, "no_access")}
    assert runner.runs() == []


def test_duplicates_are_read_once(engine, runner, tmp_path):
    [p] = images(tmp_path, "once")
    assert engine.recognize([p, p, p]) == {p: OcrResult("once", 0.9)}
    assert len(runner.runs()[0]) == 3


def test_batches(engine, runner, tmp_path):
    paths = images(tmp_path, *[f"image {i}" for i in range(120)])
    got = engine.recognize(paths)
    assert [len(a) - 2 for a in runner.runs()] == [50, 50, 20]
    assert all(got[p].text == f"image {i}" for i, p in enumerate(paths))
    assert [kw["timeout"] for a, kw in runner.calls if a[1:2] == ["--"]] == [engine.timeout] * 3


def test_images_the_helper_skips_are_reported(engine, tmp_path, monkeypatch):
    paths = images(tmp_path, "a", "b")
    monkeypatch.setattr(engine, "runner", lambda args, **kw: done(args, 0, line(0, text="a",
                                                                                 confidence=1)))
    engine._binary = Path("/fake/helper")
    got = engine.recognize(paths)
    assert got[paths[0]] == OcrResult("a", 1.0)
    assert got[paths[1]] == OcrResult("", 0.0, "no_result")


def test_a_crash_blames_one_image_and_the_rest_are_read(engine, runner, tmp_path):
    paths = images(tmp_path, "one", "two", "CRASH", "four", "five")
    got = engine.recognize(paths)
    assert got[paths[2]] == OcrResult("", 0.0, "crashed")
    assert [got[p].text for p in paths] == ["one", "two", "", "four", "five"]
    runs = runner.runs()
    assert len(runs) == 2 and runs[1][2:] == [str(paths[3]), str(paths[4])]


def test_a_crash_after_the_last_image_is_harmless(engine, tmp_path):
    paths = images(tmp_path, "a")
    engine._binary = Path("/fake/helper")
    engine.runner = lambda args, **kw: done(args, -6, line(0, text="a", confidence=0.5))
    assert engine.recognize(paths) == {paths[0]: OcrResult("a", 0.5)}


def test_a_slow_batch_continues_without_blame(engine, tmp_path):
    """A timeout after some progress just means a big batch: the rest get a fresh run."""
    paths = images(tmp_path, "a", "b", "c", "d")
    runs = []

    def slow(args, **kw):
        runs.append(args[2:])
        if len(runs) == 1:                       # first run: two images, then out of time
            raise subprocess.TimeoutExpired(args, kw["timeout"],
                                            output=line(0, text="a", confidence=1)
                                            + line(1, text="b", confidence=1) + b'{"ind')
        return done(args, 0, b"".join(line(i, text=Path(p).read_text(), confidence=1)
                                      for i, p in enumerate(args[2:])))

    engine._binary = Path("/fake/helper")
    engine.runner = slow
    got = engine.recognize(paths)
    assert [got[p].text for p in paths] == ["a", "b", "c", "d"]
    assert runs[1] == [str(paths[2]), str(paths[3])]


def test_a_slow_mac_is_not_a_failure(engine, tmp_path):
    """Timeouts that still make progress never use up the failure allowance."""
    paths = images(tmp_path, *[f"img {i}" for i in range(ocr.MAX_FAILURES * 3)])

    def one_at_a_time(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"],
                                        output=line(0, text=Path(args[2]).read_text(), confidence=1))

    engine._binary = Path("/fake/helper")
    engine.runner = one_at_a_time
    got = engine.recognize(paths)
    assert [got[p].text for p in paths] == [f"img {i}" for i in range(len(paths))]


def test_an_image_that_hangs_is_blamed(engine, runner, tmp_path):
    paths = images(tmp_path, "HANG", "fine")
    got = engine.recognize(paths)
    assert got[paths[0]] == OcrResult("", 0.0, "timeout")
    assert got[paths[1]].text == "fine"


def test_too_many_failures_skip_the_rest(engine, runner, tmp_path):
    paths = images(tmp_path, "ok", *["CRASH"] * 4, "never", "reached")
    got = engine.recognize(paths)
    assert got[paths[0]].text == "ok"
    assert [got[p].error for p in paths[1:5]] == ["crashed"] * 4
    assert [got[p].error for p in paths[5:]] == ["skipped", "skipped"]
    assert len(runner.runs()) == ocr.MAX_FAILURES + 1


def test_a_helper_that_never_answers_is_unavailable(engine, tmp_path):
    paths = images(tmp_path, *["x"] * 6)
    engine._binary = Path("/fake/helper")
    engine.runner = lambda args, **kw: done(args, -9)
    with pytest.raises(OcrUnavailable, match="keeps failing"):
        engine.recognize(paths)


def test_helper_that_cannot_start(engine, tmp_path):
    paths = images(tmp_path, "x")
    engine._binary = Path("/fake/helper")

    def gone(args, **kw):
        raise OSError(8, "Exec format error", args[0])
    engine.runner = gone
    with pytest.raises(OcrUnavailable, match="couldn't start: OSError"):
        engine.recognize(paths)


def test_a_helper_removed_mid_run_is_rebuilt_once(engine, runner, tmp_path):
    """Another Hearth process built a newer helper and deleted this one: rebuild, carry on."""
    paths = images(tmp_path, "a", "b")
    assert engine.available()[0]
    engine.binary_path().unlink()

    def real_exec(args, **kw):              # like the OS: a missing program can't be run
        if args[0] not in (ocr.XCODE_SELECT, ocr.SWIFTC) and not Path(args[0]).exists():
            raise FileNotFoundError(2, "No such file", args[0])
        return runner(args, **kw)
    engine.runner = real_exec
    got = engine.recognize(paths)
    assert [got[p].text for p in paths] == ["a", "b"]
    assert len(runner.compiles()) == 2


def test_a_helper_that_keeps_vanishing_is_unavailable(engine, tmp_path):
    paths = images(tmp_path, "a")
    engine._binary = Path("/fake/helper")

    def gone(args, **kw):
        if args[0] in (ocr.XCODE_SELECT, ocr.SWIFTC) or len(args) == 1:
            return FakeRunner()(args, **kw)
        raise FileNotFoundError(2, "No such file", args[0])
    engine.runner = gone
    with pytest.raises(OcrUnavailable, match="couldn't start"):
        engine.recognize(paths)


def test_a_slow_launch_check_keeps_the_helper(engine, mac):
    """A launch check that times out on a busy Mac must not delete a helper that another
    Hearth process may be using."""
    assert engine.available()[0]
    helper = engine.binary_path()

    def slow(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"])
    ok, why = OcrEngine(cache_dir=mac / "bin", runner=slow).available()
    assert not ok and "in time" in why
    assert helper.exists()


def test_a_planted_helper_is_not_run(engine, runner, mac, tmp_path):
    """Only a regular, private file this user owns is reused: a symlink (or a file others can
    write) at the helper's path is replaced by a fresh build, never run."""
    assert engine.available()[0]
    helper = engine.binary_path()
    script = tmp_path / "planted.sh"
    script.write_text("#!/bin/sh\ntouch planted\n")
    script.chmod(0o777)
    helper.unlink()
    helper.symlink_to(script)
    fresh = OcrEngine(cache_dir=mac / "bin", runner=runner)
    assert fresh.available()[0]
    assert not helper.is_symlink() and len(runner.compiles()) == 2

    helper.chmod(0o722)
    again = OcrEngine(cache_dir=mac / "bin", runner=runner)
    assert again.available()[0]
    assert len(runner.compiles()) == 3 and stat.S_IMODE(helper.stat().st_mode) == 0o700


def test_leftovers_of_a_killed_build_are_removed(engine, mac):
    folder = mac / "bin"
    folder.mkdir()
    old = folder / ".hearth-ocr-0123456789ab.x1y2z3.tmp"
    young = folder / ".hearth-ocr-0123456789ab.q9w8e7.tmp"
    unrelated = folder / ".other.tmp"
    for p in (old, young, unrelated):
        p.write_bytes(b"half a helper")
    past = time.time() - ocr.COMPILE_TIMEOUT - 60
    os.utime(old, (past, past))
    assert engine.available()[0]
    assert not old.exists() and young.exists() and unrelated.exists()


def test_bad_images_first_never_make_ocr_unavailable(engine, runner, tmp_path):
    """Copies of one broken download at the head of the list: they're blamed, the rest wait
    for the next run, and OCR itself is still fine."""
    paths = images(tmp_path, *["CRASH"] * 4, "good one", "good two")
    got = engine.recognize(paths)
    assert [got[p].error for p in paths[:4]] == ["crashed"] * 4
    assert [got[p].error for p in paths[4:]] == ["skipped", "skipped"]


@pytest.mark.parametrize("output, expected", [
    (b'{"index": 0, "text": "hi", "confidence": 1' + b"0" * 400 + b"}\n", OcrResult("hi", 0.0)),
    (line(0, error="unreadable"), OcrResult("", 0.0, "unreadable")),
    (line(0, error="too_large"), OcrResult("", 0.0, "too_large")),
    (line(0, error="Invoice 4821 from Dr. Smith"), OcrResult("", 0.0, "failed")),  # never echoed
    (line(0, error=None), OcrResult("", 0.0, "failed")),
    (line(0, error=["unreadable"]), OcrResult("", 0.0, "failed")),
    (line(0, error="not_downloaded"), OcrResult("", 0.0, "not_downloaded")),
    (line(0, text="hi", confidence=7), OcrResult("hi", 1.0)),
    (line(0, text="hi", confidence=-1), OcrResult("hi", 0.0)),
    (line(0, text="hi", confidence=0.93333), OcrResult("hi", 0.933)),
    (line(0, text="hi", confidence="high"), OcrResult("hi", 0.0)),
    (line(0, text="hi", confidence=True), OcrResult("hi", 0.0)),
    (b'{"index": 0, "text": "hi", "confidence": NaN}\n', OcrResult("hi", 0.0)),
    (line(0, text="   ", confidence=0.8), OcrResult("", 0.0)),
    (line(0, text=["not", "text"]), OcrResult("", 0.0, "no_result")),
    (b"garbage\n\xff\xfe\n[1, 2]\n" + line(5, text="out of range") + line(-1, text="neg")
     + line(True, text="bool index") + line(0, text="real", confidence=0.5)
     + line(0, text="duplicate", confidence=0.1), OcrResult("real", 0.5)),
])
def test_helper_output_is_validated(engine, tmp_path, output, expected):
    [p] = images(tmp_path, "x")
    engine._binary = Path("/fake/helper")
    engine.runner = lambda args, **kw: done(args, 0, output)
    assert engine.recognize([p]) == {p: expected}


def test_result_is_immutable():
    r = OcrResult("text", 0.5)
    with pytest.raises(AttributeError):
        r.text = "other"
    assert r.error is None


# --- the fake helper through a real subprocess ----------------------------------------------

FAKE_HELPER = """\
import json, os, signal, sys, time
paths = sys.argv[2:] if sys.argv[1:2] == ["--"] else sys.argv[1:]
for i, p in enumerate(paths):
    body = open(p).read()
    if body == "HANG":
        time.sleep(30)
    if body == "CRASH":
        # SIGKILL, not abort(): a real abrupt death, but macOS writes no crash report and
        # shows no "Python quit unexpectedly" dialog for it.
        os.kill(os.getpid(), signal.SIGKILL)
    sys.stdout.write(json.dumps({"index": i, "text": os.path.basename(p), "confidence": 1}) + "\\n")
    sys.stdout.flush()
"""


def test_real_subprocess_plumbing(mac, tmp_path):
    """Partial output survives a real timeout and a real crash (SIGKILL), and file names with
    spaces, newlines and shell syntax arrive intact."""
    engine = OcrEngine(cache_dir=mac / "bin", timeout=2.0)
    helper = engine.binary_path()
    helper.parent.mkdir(parents=True)
    helper.write_text(f"#!{sys.executable}\n{FAKE_HELPER}")
    helper.chmod(0o700)

    folder = tmp_path / "in"
    folder.mkdir()
    names = ["a b.png", "$(touch pwned).png", "HANG.png", "new\nline.png", "CRASH.png", "z.png"]
    paths = []
    for n in names:
        (folder / n).write_text(n.split(".")[0] if n.split(".")[0] in ("HANG", "CRASH") else "ok")
        paths.append(folder / n)

    start = time.monotonic()
    got = engine.recognize(paths)
    assert time.monotonic() - start < 20
    assert got[paths[2]] == OcrResult("", 0.0, "timeout")
    assert got[paths[4]] == OcrResult("", 0.0, "crashed")
    for i in (0, 1, 3, 5):
        assert got[paths[i]] == OcrResult(names[i], 1.0)
    assert not (Path.cwd() / "pwned").exists() and not (folder / "pwned").exists()


# --- real Vision on this Mac ----------------------------------------------------------------

def _can_compile() -> bool:
    if sys.platform != "darwin" or not Path(ocr.SWIFTC).exists():
        return False
    try:
        return subprocess.run([ocr.XCODE_SELECT, "-p"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


needs_mac = pytest.mark.skipif(not _can_compile(), reason="needs macOS with the Swift compiler")


def pdf_page(items, width=612, height=792, angle=0.0) -> bytes:
    """A one-page PDF with Helvetica text at (x, y, size, text), tilted by `angle` degrees: a
    stand-in for a screenshot or a photographed page once sips renders it to a bitmap."""
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    content = "".join(f"BT /F1 {size} Tf {c:.5f} {s:.5f} {-s:.5f} {c:.5f} {x} {y} Tm ({text}) Tj ET\n"
                      for x, y, size, text in items)
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n"
            "%%EOF\n").encode()
    return out


def render(folder: Path, name: str, items, fmt="png", **page) -> Path:
    pdf = folder / f"{name}.pdf"
    pdf.write_bytes(pdf_page(items, **page))
    out = folder / f"{name}.{fmt}"
    subprocess.run(["/usr/bin/sips", "-s", "format", fmt, str(pdf), "--out", str(out)],
                   capture_output=True, check=True, timeout=60)
    pdf.unlink()
    return out


def png_bomb(path: Path, side: int) -> None:
    """A valid all-white greyscale PNG, tiny on disk and huge once decoded."""
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    z = zlib.compressobj(9)
    row = b"\x00" + b"\xff" * side
    idat = b"".join(z.compress(row) for _ in range(side)) + z.flush()
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0))
                     + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


@pytest.fixture(scope="module")
def vision(tmp_path_factory):
    cache = tmp_path_factory.mktemp("ocr-bin")
    engine = OcrEngine(cache_dir=cache)
    start = time.monotonic()
    ok, why = engine.available()
    engine.compile_seconds = time.monotonic() - start
    assert ok, why
    return engine


INVOICE = [(50, 700, 40, "Invoice 4821 due Friday"), (50, 640, 28, "Total 312.50 EUR")]


@needs_mac
def test_vision_reads_rendered_text_in_every_format(vision, tmp_path):
    print(f"\nhelper build: {vision.compile_seconds:.1f} s")
    paths = [render(tmp_path, "invoice", INVOICE, fmt)
             for fmt in ("png", "jpeg", "heic", "tiff", "gif")]
    start = time.monotonic()
    got = vision.recognize(paths)
    per_image = (time.monotonic() - start) / len(paths)
    print(f"OCR: {per_image:.2f} s per image ({len(paths)} images, one helper run)")
    for p in paths:
        r = got[p]
        assert r.error is None, (p.suffix, r)
        assert r.text.splitlines()[0] == "Invoice 4821 due Friday", p.suffix
        assert "312.50" in r.text
        assert 0.5 < r.confidence <= 1.0


@needs_mac
def test_vision_orders_lines_top_to_bottom_and_rows_left_to_right(vision, tmp_path):
    receipt = render(tmp_path, "receipt", [
        (50, 560, 36, "Total"), (450, 560, 36, "5.75"),          # drawn first, lowest on page
        (450, 700, 30, "3.50"), (50, 700, 30, "Coffee"),
        (50, 640, 30, "Bagel"), (450, 640, 30, "2.25"),
    ])
    assert vision.recognize([receipt])[receipt].text == "Coffee 3.50\nBagel 2.25\nTotal 5.75"


@needs_mac
def test_vision_joins_short_table_cells_into_rows(vision, tmp_path):
    table = render(tmp_path, "table", [
        (50, 700, 32, "Name"), (300, 700, 32, "Day"), (550, 700, 32, "Amount"),
        (50, 650, 32, "Priya"), (300, 650, 32, "12 May"), (550, 650, 32, "40.00"),
    ], width=800, height=792)
    assert vision.recognize([table])[table].text == "Name Day Amount\nPriya 12 May 40.00"


LEFT_COLUMN = ["The council approved the new", "library budget on Monday after",
               "a long debate about opening", "hours at the branches."]
RIGHT_COLUMN = ["Train services will be reduced", "over the holiday weekend due",
                "to engineering work on the", "main line near the station."]


@needs_mac
def test_vision_reads_two_columns_one_after_the_other(vision, tmp_path):
    """Side by side on each row, but never fused into one line: that would make sentences
    that were never written ("The council approved the new Train services will be reduced")."""
    article = render(tmp_path, "article", [
        *[(60, 800 - 32 * i, 24, s) for i, s in enumerate(LEFT_COLUMN)],
        *[(760, 800 - 32 * i, 24, s) for i, s in enumerate(RIGHT_COLUMN)],
    ], width=1400, height=900)
    assert vision.recognize([article])[article].text.splitlines() == LEFT_COLUMN + RIGHT_COLUMN


@needs_mac
def test_vision_keeps_a_sidebar_apart_from_the_messages(vision, tmp_path):
    shot = render(tmp_path, "mail", [
        *[(40, 800 - 40 * i, 24, s) for i, s in enumerate(["Inbox", "Drafts", "Sent", "Archive"])],
        *[(400, 800 - 40 * i, 24, s) for i, s in enumerate(
            [SENTENCES[0], SENTENCES[2], SENTENCES[3], SENTENCES[4]])],
    ], width=1440, height=900)
    assert vision.recognize([shot])[shot].text.splitlines() == [
        "Inbox", "Drafts", "Sent", "Archive",
        SENTENCES[0], SENTENCES[2], SENTENCES[3], SENTENCES[4]]


@needs_mac
def test_vision_keeps_a_chat_in_order(vision, tmp_path):
    """Bubbles on the left and right alternate: they are not two columns."""
    chat = [(40, 800, 24, "Are you coming to dinner tonight"),
            (700, 760, 24, "Yes I will be there at 8"),
            (40, 720, 24, "Great see you then"),
            (700, 680, 24, "Should I bring anything")]
    shot = render(tmp_path, "chat", chat, width=1200, height=900)
    assert vision.recognize([shot])[shot].text.splitlines() == [t for *_, t in chat]


RIGHT_WITH_SHORT = ["Train services will be reduced", "over the holiday weekend due",
                    "to engineering work that runs", "until May 12.",
                    "Buses will replace trains on", "the main line."]
LEFT_LONGER = LEFT_COLUMN[:3] + ["hours at the branches and", "a narrow vote in favour",
                                 "of the new opening times."]


@needs_mac
def test_vision_keeps_short_column_lines_in_their_column(vision, tmp_path):
    """A paragraph's short last line, or a short dated one, is still part of its column: it
    must not be fused to the other column ("hours at the branches and until May 12.")."""
    article = render(tmp_path, "short-lines", [
        *[(60, 800 - 32 * i, 24, s) for i, s in enumerate(LEFT_LONGER)],
        *[(760, 800 - 32 * i, 24, s) for i, s in enumerate(RIGHT_WITH_SHORT)],
    ], width=1400, height=900)
    assert vision.recognize([article])[article].text.splitlines() == LEFT_LONGER + RIGHT_WITH_SHORT


@needs_mac
def test_vision_keeps_short_replies_apart_from_a_sidebar(vision, tmp_path):
    folders = ["Inbox", "Drafts", "Sent", "Archive"]
    messages = [SENTENCES[0], "The signed one", SENTENCES[2], "Will do tonight"]
    shot = render(tmp_path, "mail-short", [
        *[(40, 800 - 40 * i, 24, s) for i, s in enumerate(folders)],
        *[(400, 800 - 40 * i, 24, s) for i, s in enumerate(messages)],
    ], width=1440, height=900)
    assert vision.recognize([shot])[shot].text.splitlines() == folders + messages


@needs_mac
def test_vision_reads_columns_whole_across_paragraph_breaks(vision, tmp_path):
    """Blank lines between paragraphs, on different rows in each column."""
    left = ["The council approved the new", "library budget on Monday after", None,
            "A long debate about opening", "hours at the branches ended",
            "with a narrow vote in favour"]
    right = ["Train services will be reduced", "over the holiday weekend due",
             "to engineering work on the", None, "Buses will replace the trains",
             "between the two main towns"]
    page = render(tmp_path, "paragraphs", [
        *[(60, 800 - 32 * i, 24, s) for i, s in enumerate(left) if s],
        *[(760, 800 - 32 * i, 24, s) for i, s in enumerate(right) if s],
    ], width=1400, height=900)
    assert vision.recognize([page])[page].text.splitlines() == \
        [s for s in left if s] + [s for s in right if s]


@needs_mac
def test_vision_keeps_a_label_with_its_value(vision, tmp_path):
    form = render(tmp_path, "form", [
        (60, 800, 24, "Name:"), (360, 800, 24, "Priya Sharma"),
        (60, 760, 24, "Address:"), (360, 760, 24, "14 Rose Street, Pune 411001"),
        (60, 720, 24, "Phone:"), (360, 720, 24, "020 7946 0018"),
    ], width=1000, height=900)
    assert vision.recognize([form])[form].text.splitlines() == [
        "Name: Priya Sharma", "Address: 14 Rose Street, Pune 411001", "Phone: 020 7946 0018"]


@needs_mac
def test_vision_reads_a_long_scrolling_screenshot_at_full_size(vision, tmp_path):
    """A full-page capture is tall and narrow: shrinking its long side to 4096 px turns 20 px
    text into 7 px text and garbles it (wrong amounts, too). The area is what's limited."""
    lines = [f"{s} item {i}" for i, s in enumerate(SENTENCES * 8, start=10)]
    page = render(tmp_path, "tall", [(60, 9900 - 200 * i, 20, s) for i, s in enumerate(lines)],
                  width=1200, height=10000)
    assert vision.recognize([page])[page].text.splitlines() == lines


SENTENCES = [
    "Send the draft to Priya before Thursday",
    "Quarterly budget review moved to room 4",
    "Flight BA 117 leaves at 7:40 from gate 22",
    "Renew the passport before the end of March",
    "Dentist appointment on the 14th at 10:30",
    "Pay the electricity bill of 86.20 pounds",
]


@needs_mac
def test_vision_reads_small_text_in_a_full_screen_retina_screenshot(vision, tmp_path):
    """20 px text on a 2880x1800 screen. Vision shrinks big images, and read whole this comes
    back garbled ("send the drant to Priva betore hursdav"): the tiles fix it."""
    shot = render(tmp_path, "screen", [(80, 1700 - 36 * i, 20, s) for i, s in enumerate(SENTENCES)],
                  width=2880, height=1800)
    assert vision.recognize([shot])[shot].text.splitlines() == SENTENCES


@needs_mac
def test_vision_finds_a_lone_line_on_an_empty_screen(vision, tmp_path):
    """Read whole, a single 22 px line on an empty 2880x1800 screen isn't found at all."""
    shot = render(tmp_path, "empty", [(100, 1700, 22, SENTENCES[0]), (2500, 100, 22, "Page 3 of 7")],
                  width=2880, height=1800)
    assert vision.recognize([shot])[shot].text.splitlines() == [SENTENCES[0], "Page 3 of 7"]


@needs_mac
def test_vision_keeps_headings_and_lines_that_cross_tile_edges(vision, tmp_path):
    shot = render(tmp_path, "crossing", [
        (80, 1700, 20, SENTENCES[0]),
        (700, 860, 110, "Quarterly Budget Review"),              # big, across both tile seams
        (1200, 1000, 22, "Meeting moved to Tuesday at 3 pm in room 4"),
        (1300, 780, 22, "Invoice number 4821 is due on Friday the 14th"),
    ], width=2880, height=1800)
    assert vision.recognize([shot])[shot].text.splitlines() == [
        SENTENCES[0], "Meeting moved to Tuesday at 3 pm in room 4", "Quarterly Budget Review",
        "Invoice number 4821 is due on Friday the 14th"]


@needs_mac
@pytest.mark.parametrize("angle", [-4, 5])
def test_vision_keeps_the_lines_of_a_tilted_photo_apart(vision, tmp_path, angle):
    """A photographed page is rarely straight; its lines' boxes overlap but must not merge."""
    page = render(tmp_path, "photo", [(300, 2700 - 80 * i, 48, s + " and more of the same")
                                      for i, s in enumerate(SENTENCES)],
                  fmt="jpeg", width=4032, height=3024, angle=angle)
    assert vision.recognize([page])[page].text.splitlines() == [
        s + " and more of the same" for s in SENTENCES]


@needs_mac
def test_vision_problems_are_per_image(vision, tmp_path):
    blank = render(tmp_path, "blank", [])
    junk = tmp_path / "junk.png"
    junk.write_bytes(os.urandom(4096))
    bomb = tmp_path / "bomb.png"
    png_bomb(bomb, 10_001)                                        # 100 megapixels + a bit
    locked = render(tmp_path, "locked", INVOICE)
    locked.chmod(0)
    good = render(tmp_path, "good", INVOICE)
    missing = tmp_path / "missing.png"
    try:
        got = vision.recognize([blank, junk, bomb, locked, missing, good])
    finally:
        locked.chmod(0o600)
    assert got[blank] == OcrResult("", 0.0)
    assert got[junk] == OcrResult("", 0.0, "unreadable")
    assert got[bomb] == OcrResult("", 0.0, "too_large")
    assert got[locked] == OcrResult("", 0.0, "no_access")
    assert got[missing] == OcrResult("", 0.0, "missing")
    assert "Invoice 4821" in got[good].text


@needs_mac
def test_vision_helper_is_reused_across_engines(vision):
    other = OcrEngine(cache_dir=vision.cache_dir)
    start = time.monotonic()
    assert other.available()[0]
    assert time.monotonic() - start < 5                            # no rebuild
    assert other.binary_path() == vision.binary_path()
    assert shutil.which(str(other.binary_path()))
