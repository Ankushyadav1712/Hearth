"""Shared types for data sources.

A source reads new data since a cursor and returns `Item`s: self-contained units of text (a file,
a note, a window of a chat) that the triage step judges one at a time. Sources never write to the
databases they read, and never persist raw text themselves.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

# Seconds between the Unix epoch and Apple's Core Data epoch (2001-01-01).
APPLE_EPOCH = 978307200

MAX_ITEM_CHARS = 8000

AVAILABLE, NOT_FOUND, NEEDS_FDA = "available", "not found", "needs Full Disk Access"


def apple_time(value: float | int | None) -> float | None:
    """Core Data / Messages timestamp → Unix seconds. Handles s, µs and ns resolutions."""
    if value is None:
        return None
    v = float(value)
    if v > 1e17:
        v /= 1e9
    elif v > 1e14:
        v /= 1e6
    return v + APPLE_EPOCH


# Year 1 .. 9999: outside that a date can't even be formatted, so it is certainly corrupt.
MIN_TS, MAX_TS = -62135596800, 253402300799


def sane_ts(value) -> bool:
    return (isinstance(value, (int, float)) and value == value      # not NaN
            and MIN_TS < value < MAX_TS)


def to_apple_time(unix: float) -> float:
    return unix - APPLE_EPOCH


def clip(text: str, limit: int = MAX_ITEM_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "\n[…truncated]"


@dataclass
class Item:
    source: str
    key: str                  # stable within the source
    kind: str                 # "file" | "note" | "chat"
    title: str
    text: str
    ts: float                 # Unix seconds of the newest content in the item
    meta: dict = field(default_factory=dict)
    # For text made afresh on every read (an image model's description, whose wording can vary):
    # what the item is, so re-reading it doesn't look like a change. None: the text itself.
    identity: str | None = None

    @property
    def content_hash(self) -> str:
        basis = self.identity if self.identity is not None else f"{self.title}\n{self.text}"
        return hashlib.sha256(basis.encode()).hexdigest()


@dataclass
class Batch:
    items: list[Item]
    cursor: str | None        # store this and pass it back next run
    notes: list[str] = field(default_factory=list)   # for the run summary: counts, never content
    # Keys the source positively knows are gone (a cancelled event, one in a calendar the user
    # now skips): Hearth forgets them. Never "whatever this read didn't return": a read can come
    # back short (an account resyncing, a cache being rebuilt) without anything being gone.
    gone: list[str] = field(default_factory=list)


class SourceUnavailable(RuntimeError):
    def __init__(self, status: str, detail: str = ""):
        super().__init__(f"{status}{': ' + detail if detail else ''}")
        self.status = status


TERMINAL_APPS = {
    "iTerm.app": "iTerm",
    "Apple_Terminal": "Terminal",
    "vscode": "Visual Studio Code (or the editor running this terminal)",
    "WarpTerminal": "Warp",
    "ghostty": "Ghostty",
    "WezTerm": "WezTerm",
}


def fda_app() -> str:
    """The app macOS checks for Full Disk Access when this process reads protected files.

    Permission belongs to the app that started Hearth, not to Hearth: a terminal when run by
    hand, or the Python executable itself when launchd runs the nightly job.
    """
    import os
    import sys

    term = os.environ.get("TERM_PROGRAM", "")
    if term:
        return TERMINAL_APPS.get(term, term)
    return f"the Python app at {Path(sys.executable).resolve()}"


def explain(error: "SourceUnavailable") -> str:
    """A one-line reason a source could not be read, with the fix. No content, only paths."""
    if error.status == NEEDS_FDA:
        return (f"needs Full Disk Access: turn it on for {fda_app()} in System Settings → "
                "Privacy & Security → Full Disk Access, then restart it")
    return str(error)


def probe(path: Path) -> str:
    """Can we read this file? Returns AVAILABLE, NOT_FOUND or NEEDS_FDA."""
    try:
        with open(path, "rb") as f:
            f.read(1)
        return AVAILABLE
    except FileNotFoundError:
        return NOT_FOUND
    except PermissionError:
        return NEEDS_FDA


class Source:
    name = ""

    def status(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self, cursor: str | None) -> Batch:  # pragma: no cover - interface
        raise NotImplementedError
