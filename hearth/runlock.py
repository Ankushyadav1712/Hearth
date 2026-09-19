"""One full run at a time, whoever starts it: the nightly job, `hearth run`, the dashboard,
the menu bar.

An exclusive flock on ~/.hearth/run.lock. The holder writes who it is ({pid, origin,
started_at}) into the file, so a refused run can say what it is waiting for. The lock goes away
with the process that holds it, so a crash never leaves Hearth locked.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from . import config

WAIT = 5.0                   # seconds to wait for a run that is just finishing


class RunBusy(RuntimeError):
    """Another run holds the lock."""

    def __init__(self, holder: dict | None):
        self.holder = holder or {}
        super().__init__(describe(self.holder))


def lock_path() -> Path:
    return config.data_dir() / "run.lock"


def describe(holder: dict | None) -> str:
    """"a run is already in progress (nightly, since 03:00)", without any content."""
    holder = holder or {}
    origin = holder.get("origin") or "another"
    since = holder.get("started_at")
    when = ""
    if isinstance(since, (int, float)):
        try:
            when = ", since " + time.strftime("%H:%M", time.localtime(since))
        except (OverflowError, OSError, ValueError):
            when = ""
    return f"a run is already in progress ({origin}{when})"


def _open() -> int:
    config.ensure_private_dir(config.data_dir())
    return os.open(lock_path(), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, config.FILE_MODE)


def _read(fd: int) -> dict | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        data = json.loads(os.read(fd, 4096).decode("utf-8", errors="replace") or "null")
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@contextmanager
def hold(origin: str, wait: float = WAIT):
    """Hold the run lock for the block, or raise RunBusy after `wait` seconds."""
    fd = _open()
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RunBusy(_read(fd)) from None
                time.sleep(0.1)
        held = Held(fd, {"pid": os.getpid(), "origin": origin, "started_at": time.time(),
                         "step": "starting"})
        held.step("starting")
        try:
            yield held
        finally:
            os.ftruncate(fd, 0)          # no record of a finished run is left for a reader
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class Held:
    """The lock while it's held: who holds it, and which step the run is on."""

    def __init__(self, fd: int, info: dict):
        self._fd = fd
        self.info = info

    def step(self, name: str) -> None:
        self.info["step"] = name
        data = json.dumps(self.info).encode()
        try:
            # Written over the old text, then cut to length: never empty in between.
            os.pwrite(self._fd, data, 0)
            os.ftruncate(self._fd, len(data))
        except OSError:
            pass                        # only the status display loses the step name


def _alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def holder() -> dict | None:
    """Who holds the lock right now, or None when no run is going."""
    try:
        fd = _open()
    except OSError:
        return None
    try:
        # The lock is also busy for a moment while a run is taking or giving it up, or while
        # another reader is looking: look again until it is free, or held by a run that has
        # said who it is (a record left by a run that was killed doesn't count).
        for attempt in range(6):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                info = _read(fd)
                if info and _alive(info.get("pid")):
                    return info
                if attempt < 5:
                    time.sleep(0.02)
                continue
            fcntl.flock(fd, fcntl.LOCK_UN)
            return None
        return {}
    finally:
        os.close(fd)
