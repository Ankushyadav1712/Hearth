"""On-device text recognition for images, using Apple's Vision framework.

Python can't call Vision directly, so a small Swift program (hearth/native/ocr.swift) does the
work. It is compiled on this Mac with the Xcode Command Line Tools the first time it's needed,
cached under ~/.hearth/bin with the source's hash in its name (a new Hearth version rebuilds it),
and run with image paths as a plain argument list: no shell, nothing downloaded, nothing sent
anywhere. It prints one JSON line per image as soon as that image is done, so when it crashes or
times out, everything it finished is kept and the image it was working on is the one to blame.

Files that iCloud has moved off the Mac ("Optimize Mac Storage") are never opened: reading one
would download it. Python skips them, and the helper refuses to fetch them too.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import config

SOURCE = Path(__file__).with_name("native") / "ocr.swift"
SWIFTC = "/usr/bin/swiftc"
XCODE_SELECT = "/usr/bin/xcode-select"
BINARY_PREFIX = "hearth-ocr-"
BATCH_SIZE = 50             # images per helper run
COMPILE_TIMEOUT = 600.0     # a cold first build takes ~20 s; slow disks and busy Macs more
LAUNCH_TIMEOUT = 30.0
LAUNCHED, NO_EXEC, NO_START, SLOW = "launched", "no_exec", "no_start", "slow"
MAX_FAILURES = 3            # images the helper may die on per call; after one more, the rest wait
MAX_ERROR_CHARS = 160
SF_DATALESS = 0x40000000    # stat flag: the file's content is in iCloud, not on this Mac

# Codes the helper may report; anything else is reported as "failed" so its output can never
# smuggle content into logs. The first three are also found on this side, before the helper runs.
MISSING, NO_ACCESS, NOT_DOWNLOADED = "missing", "no_access", "not_downloaded"
HELPER_ERRORS = frozenset({MISSING, NO_ACCESS, NOT_DOWNLOADED, "unreadable", "too_large",
                           "vision_failed"})
# Added on this side: CRASHED/TIMEOUT blame the image the helper died on; SKIPPED means Hearth
# gave up on the rest after MAX_FAILURES of those; NO_RESULT means the helper exited cleanly
# without reporting the image.
CRASHED, TIMEOUT, SKIPPED, NO_RESULT, FAILED = "crashed", "timeout", "skipped", "no_result", "failed"

NO_TOOLS = ("no Swift compiler: install Apple's Command Line Tools with "
            "`xcode-select --install`")


class OcrUnavailable(RuntimeError):
    """Text recognition can't run at all on this Mac (not macOS, no Swift compiler, ...)."""


class _HelperGone(Exception):
    """The cached helper vanished or lost its permissions while an engine was using it."""


@dataclass(frozen=True)
class OcrResult:
    text: str                   # recognised text, lines joined with "\n"; "" if none
    confidence: float           # mean confidence 0..1 (0.0 if no text)
    error: str | None = None    # short reason this image couldn't be read (never its content)


def _failed(code: str) -> OcrResult:
    return OcrResult("", 0.0, code)


def _local_problem(path: Path) -> str | None:
    """Why this path can't be read without leaving the Mac, or None if it's a local file."""
    try:
        st = path.stat()
    except PermissionError:
        return NO_ACCESS
    except (OSError, ValueError):
        return MISSING
    if not stat.S_ISREG(st.st_mode):
        return MISSING
    if getattr(st, "st_flags", 0) & SF_DATALESS:
        return NOT_DOWNLOADED
    return None


def _short_error(stderr: str) -> str:
    """The first compiler error, without the source path, cut to one short line."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    first = next((ln for ln in lines if "error:" in ln), lines[0] if lines else "no output")
    first = first.split("error:", 1)[-1].strip() or first
    return first[:MAX_ERROR_CHARS]


def _parse(output: bytes, count: int) -> dict[int, OcrResult]:
    """Helper stdout → results by argument index. Malformed or unexpected lines are ignored."""
    got: dict[int, OcrResult] = {}
    for raw in (output or b"").splitlines():
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue                        # e.g. a line cut short by a crash
        if not isinstance(obj, dict):
            continue
        index = obj.get("index")
        if type(index) is not int or not 0 <= index < count or index in got:
            continue
        if "error" in obj:
            code = obj["error"]
            got[index] = _failed(code if isinstance(code, str) and code in HELPER_ERRORS
                                 else FAILED)
            continue
        text = obj.get("text")
        if not isinstance(text, str):
            continue
        text = text.strip()
        conf = obj.get("confidence")
        try:
            conf = float(conf) if text and type(conf) in (int, float) else 0.0
        except OverflowError:
            conf = 0.0                      # an integer too big for a float
        if not math.isfinite(conf):
            conf = 0.0
        got[index] = OcrResult(text, round(min(max(conf, 0.0), 1.0), 3))
    return got


class OcrEngine:
    source = SOURCE             # the Swift program; tests point this at their own copy

    def __init__(self, cache_dir: Path | None = None, runner=None,
                 timeout: float = 120.0):
        self.cache_dir = cache_dir
        self.runner = runner or subprocess.run      # looked up now, so tests can swap it
        self.timeout = timeout
        self._binary: Path | None = None
        self._problem: str | None = None

    # --- building the helper ----------------------------------------------------------------

    def bin_dir(self) -> Path:
        return self.cache_dir if self.cache_dir is not None else config.data_dir() / "bin"

    def binary_path(self) -> Path:
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()[:12]
        return self.bin_dir() / f"{BINARY_PREFIX}{digest}"

    def available(self) -> tuple[bool, str]:
        """Can images be read? Builds the helper on first use (~20 s), then reuses it."""
        if self._binary is not None:
            return True, "Apple Vision text recognition"
        if self._problem is None:
            try:
                self._binary = self._prepare()
            except OcrUnavailable as e:
                self._problem = str(e)
        if self._problem is not None:
            return False, self._problem
        return True, "Apple Vision text recognition"

    def _prepare(self) -> Path:
        if sys.platform != "darwin":
            raise OcrUnavailable("text recognition needs macOS")
        try:
            target = self.binary_path()
        except OSError as e:
            raise OcrUnavailable("the OCR helper's source is missing from this Hearth install") from e
        self._remove_leftovers(target.parent)
        if self._trusted(target):
            state = self._launches(target)
            if state == LAUNCHED:
                return target
            if state == SLOW:
                # A busy Mac, most likely. The build itself is fine, and deleting it here could
                # pull it out from under another Hearth process that's using it.
                raise OcrUnavailable("the OCR helper didn't start in time")
            # A stale or foreign build (a Mac migrated from Intel, say): replace it once.
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass                            # _compile reports why the folder can't be used
        self._compile(target)
        if self._launches(target) != LAUNCHED:
            raise OcrUnavailable("the OCR helper was built but doesn't start")
        return target

    def _trusted(self, target: Path) -> bool:
        """Is the cached helper one Hearth built: a regular file (not a link), owned by this
        user, writable by nobody else, in a folder nobody else can write to?"""
        try:
            folder = os.stat(target.parent)
            st = os.lstat(target)
        except OSError:
            return False
        uid = os.getuid()
        return (stat.S_ISDIR(folder.st_mode) and folder.st_uid == uid
                and not folder.st_mode & 0o022
                and stat.S_ISREG(st.st_mode) and st.st_uid == uid and not st.st_mode & 0o022
                and bool(st.st_mode & stat.S_IXUSR))

    def _launches(self, binary: Path) -> str:
        """Run the helper with no images: it should exit at once, successfully."""
        try:
            proc = self.runner([str(binary)], capture_output=True, timeout=LAUNCH_TIMEOUT,
                               check=False)
        except subprocess.TimeoutExpired:
            return SLOW
        except (OSError, subprocess.SubprocessError):
            return NO_EXEC
        return LAUNCHED if proc.returncode == 0 else NO_START

    def _compile(self, target: Path) -> None:
        if not Path(SWIFTC).exists():
            raise OcrUnavailable(NO_TOOLS)
        # Without the Command Line Tools, /usr/bin/swiftc is a stub that pops up an installer
        # dialog; ask xcode-select first, which just answers.
        try:
            tools = self.runner([XCODE_SELECT, "-p"], capture_output=True, timeout=LAUNCH_TIMEOUT,
                                check=False)
        except (OSError, subprocess.SubprocessError) as e:
            raise OcrUnavailable(NO_TOOLS) from e
        if tools.returncode != 0:
            raise OcrUnavailable(NO_TOOLS)

        folder = target.parent
        try:
            if self.cache_dir is None:
                config.ensure_private_dir(config.data_dir())
            config.ensure_private_dir(folder)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=folder)
            os.close(fd)
        except OSError as e:
            raise OcrUnavailable(f"couldn't create {folder}: {type(e).__name__}") from e
        tmp = Path(tmp_name)
        try:
            try:
                proc = self.runner(
                    [SWIFTC, "-O", "-swift-version", "5", "-o", str(tmp), str(self.source)],
                    capture_output=True, text=True, timeout=COMPILE_TIMEOUT, check=False)
            except subprocess.TimeoutExpired as e:
                raise OcrUnavailable("couldn't build the OCR helper: the compiler timed out") from e
            except OSError as e:
                raise OcrUnavailable(f"couldn't run the Swift compiler: {type(e).__name__}") from e
            if proc.returncode != 0:
                raise OcrUnavailable(f"couldn't build the OCR helper: {_short_error(proc.stderr)}")
            try:
                if not tmp.is_file() or tmp.stat().st_size == 0:
                    raise OcrUnavailable("couldn't build the OCR helper: the compiler wrote nothing")
                os.chmod(tmp, 0o700)
                os.replace(tmp, target)         # atomic: a half-written helper is never run
            except OSError as e:
                raise OcrUnavailable(f"couldn't install the OCR helper: {type(e).__name__}") from e
        finally:
            tmp.unlink(missing_ok=True)
        self._remove_stale(target)

    def _remove_stale(self, keep: Path) -> None:
        """Delete helpers built from older versions of the Swift source."""
        pattern = re.compile(re.escape(BINARY_PREFIX) + r"[0-9a-f]{12}")
        for old in keep.parent.glob(f"{BINARY_PREFIX}*"):
            if old != keep and pattern.fullmatch(old.name):
                try:
                    old.unlink()
                except OSError:
                    pass

    def _remove_leftovers(self, folder: Path) -> None:
        """Delete half-built helpers left by a build that was killed (a logout during the
        nightly run, say). Only old ones: a younger one may be another process's build."""
        cutoff = time.time() - COMPILE_TIMEOUT
        pattern = re.compile(r"\." + re.escape(BINARY_PREFIX) + r"[0-9a-f]{12}\..+\.tmp")
        try:
            leftovers = [p for p in folder.glob(f".{BINARY_PREFIX}*.tmp")
                         if pattern.fullmatch(p.name)]
        except OSError:
            return
        for old in leftovers:
            try:
                if os.lstat(old).st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass

    # --- reading images ---------------------------------------------------------------------

    def recognize(self, paths: list[Path]) -> dict[Path, OcrResult]:
        """Text in each image. Per-image problems become OcrResult(error=...); raises
        OcrUnavailable only when recognition can't run at all."""
        if not paths:
            return {}
        ok, why = self.available()
        if not ok:
            raise OcrUnavailable(why)
        binary = self._binary

        results: dict[Path, OcrResult] = {}
        pending: list[Path] = []
        for path in dict.fromkeys(paths):
            problem = _local_problem(path)
            if problem:
                results[path] = _failed(problem)
            else:
                pending.append(path)

        failures, answered, rebuilt = 0, False, False
        while pending:
            batch = pending[:BATCH_SIZE]
            try:
                got, failure = self._run(binary, batch)
            except _HelperGone:
                # Another Hearth process built a newer helper and removed this one, say.
                # Rebuild once; if that doesn't help, OCR really can't run.
                if rebuilt:
                    raise OcrUnavailable("the OCR helper couldn't start") from None
                rebuilt = True
                self._binary = self._problem = None
                ok, why = self.available()
                if not ok:
                    raise OcrUnavailable(why) from None
                binary = self._binary
                continue
            answered = answered or bool(got)
            for i, result in got.items():
                results[batch[i]] = result
            rest = [p for i, p in enumerate(batch) if i not in got]
            pending = pending[len(batch):]
            if failure is None:
                for path in rest:
                    results[path] = _failed(NO_RESULT)
                continue
            if not rest:
                continue                        # died on the way out; every image was done
            # Images are read in order, so the first one without an answer is the one the
            # helper died on. A timeout after some progress blames nobody: the batch was just
            # slow, and the rest get a fresh run.
            if failure == CRASHED or not got:
                results[rest[0]] = _failed(failure)
                rest = rest[1:]
                failures += 1
            pending = rest + pending
            if failures > MAX_FAILURES and pending:
                # A few images that crash the helper (copies of one broken download, say) must
                # not stop every later run: if the helper still starts, give up on the rest of
                # this call only. They're marked SKIPPED, i.e. "not read yet".
                if not answered and self._launches(binary) != LAUNCHED:
                    raise OcrUnavailable(f"the OCR helper keeps failing ({failure})")
                for path in pending:
                    results[path] = _failed(SKIPPED)
                break
        return results

    def _run(self, binary: Path, batch: list[Path]) -> tuple[dict[int, OcrResult], str | None]:
        """One helper run. Returns the results it reported and CRASHED/TIMEOUT or None."""
        # Absolute paths after "--": nothing can be mistaken for an option.
        args = [str(binary), "--", *(os.fspath(p.absolute()) for p in batch)]
        try:
            proc = self.runner(args, capture_output=True, timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired as e:
            return _parse(e.stdout or b"", len(batch)), TIMEOUT
        except (FileNotFoundError, PermissionError) as e:
            raise _HelperGone() from e
        except OSError as e:
            raise OcrUnavailable(f"the OCR helper couldn't start: {type(e).__name__}") from e
        return _parse(proc.stdout, len(batch)), (None if proc.returncode == 0 else CRASHED)
