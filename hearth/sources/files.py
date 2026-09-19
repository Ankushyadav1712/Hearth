"""Files source: plain text, Markdown, PDF and Word documents from chosen folders.

Change detection uses max(mtime, ctime): ctime moves when a file is copied, downloaded or moved
into a folder, so an old document that just arrived is still treated as new. Code projects,
hidden folders and dependency trees are skipped entirely.
"""

from __future__ import annotations

import os
import re
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from .. import config
from .base import AVAILABLE, NEEDS_FDA, NOT_FOUND, Batch, Item, Source, clip, fda_app

TEXT_EXTS = {".txt", ".md", ".markdown"}
DOC_EXTS = TEXT_EXTS | {".pdf", ".docx"}
MAX_BYTES = 25 * 1024 * 1024
MAX_DEPTH = 3
PDF_PAGES = 5
MIN_CHARS = 20
SF_DATALESS = 0x40000000    # stat flag: iCloud keeps the content online, not on this Mac
FUTURE_SLACK = 600          # a change time further ahead than this waits until it's due

SKIP_DIRS = {
    "node_modules", "__pycache__", "venv", "env", "build", "dist", "target", "Pods",
    "DerivedData", "site-packages", "Library", "Applications",
}
# A folder containing any of these is a code project: skip the whole tree.
PROJECT_MARKERS = {
    ".git", "package.json", "pyproject.toml", "setup.py", "Cargo.toml", "go.mod",
    "Package.swift", "Gemfile", "pom.xml", "build.gradle", "Makefile", "CMakeLists.txt",
}


def changed_at(st: os.stat_result) -> float:
    return max(st.st_mtime, st.st_ctime)


def _skip_dir(name: str) -> bool:
    return (
        name.startswith(".")
        or name in SKIP_DIRS
        or name.endswith((".app", ".nosync", ".photoslibrary", ".bundle", ".framework"))
    )


def walk(root: Path, max_depth: int = MAX_DEPTH, exts: frozenset[str] | set[str] = DOC_EXTS,
         max_bytes: int = MAX_BYTES, cloud_only: list | None = None):
    """Yield (path, stat) for candidate files with one of `exts` under root.

    Files iCloud keeps only online ("Optimize Mac Storage") are never yielded: opening one
    would download it. They're appended to `cloud_only` instead, when a list is given.
    """
    stack = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        names = {e.name for e in entries}
        if depth > 0 and names & PROJECT_MARKERS:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if depth < max_depth and not _skip_dir(e.name):
                        stack.append((Path(e.path), depth + 1))
                    continue
                if not e.is_file(follow_symlinks=False) or e.name.startswith((".", "~$")):
                    continue
                if Path(e.name).suffix.lower() not in exts:
                    continue
                st = e.stat(follow_symlinks=False)
                if not 0 < st.st_size <= max_bytes:
                    continue
                if getattr(st, "st_flags", 0) & SF_DATALESS:
                    if cloud_only is not None:
                        cloud_only.append((Path(e.path), st))
                    continue
                yield Path(e.path), st
            except OSError:
                continue


def take(fresh: list, limit: int, when=lambda f: f[1]) -> list:
    """The first `limit` of `fresh` (sorted by time), plus any that share the last one's time:
    the next run starts after that time, so a group of equal times is never split."""
    chosen = fresh[:limit]
    while chosen and len(chosen) < len(fresh) and when(fresh[len(chosen)]) == when(chosen[-1]):
        chosen.append(fresh[len(chosen)])
    return chosen


def settle(final: float | None, now: float) -> float | None:
    """The cursor never goes past the time of this scan: something saved just after the scan
    must still count as new, even when a file dated a little ahead was read."""
    return None if final is None else min(final, now)


def pass_cloud_only(times, since: float | None, final: float | None,
                    complete: bool) -> tuple[float | None, int]:
    """Files iCloud keeps online are passed over like files that were read, so each is
    mentioned once rather than every run; downloading one later changes its ctime, and then it
    is read. Returns the cursor (moved past them when every newer local file was handled) and
    how many were passed over."""
    fresh = [t for t in times if since is None or t > since]
    if complete and fresh:
        final = max(fresh) if final is None else max(final, *fresh)
    return final, sum(final is not None and t <= final for t in fresh)


def cloud_note(count: int, noun: str) -> list[str]:
    """The run-summary line for files left in iCloud (counts only)."""
    if not count:
        return []
    return [f"{count} {noun}(s) are only in iCloud, so they were left there "
            "(opening them would download them)."]


def blocked_note(count: int, noun: str) -> list[str]:
    """The run-summary line for files macOS wouldn't let Hearth open (counts only). They're
    passed over, so the fix is worth saying plainly."""
    if not count:
        return []
    return [f"{count} {noun}(s) couldn't be opened because macOS blocked access to them. If "
            f"that's unexpected, turn on Full Disk Access for {fda_app()} in System Settings → "
            "Privacy & Security."]


def read_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in TEXT_EXTS:
        return path.read_bytes()[: MAX_BYTES].decode("utf-8", errors="replace")
    if ext == ".pdf":
        return _read_pdf(path)
    if ext == ".docx":
        return _read_docx(path)
    return ""


def _read_pdf(path: Path) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            return ""
        pages = reader.pages[:PDF_PAGES]
        return "\n".join((p.extract_text() or "") for p in pages)
    except (PdfReadError, ValueError, KeyError, OSError, TypeError):
        return ""


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _read_docx(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            root = ElementTree.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, OSError):
        return ""
    paragraphs = []
    for p in root.iter(f"{_W}p"):
        text = "".join(t.text or "" for t in p.iter(f"{_W}t"))
        if text.strip():
            paragraphs.append(text)
    return "\n".join(paragraphs)


def _tidy(text: str) -> str:
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class FilesSource(Source):
    name = "files"

    def __init__(self, cfg: config.SourceConfig, now: float | None = None):
        self.roots = [config.expand(p) for p in cfg.paths]
        self.limit = cfg.max_files_per_run
        self.now = now                  # the scan's clock; tests set it

    def status(self) -> str:
        if not self.roots:
            return NOT_FOUND
        states = []
        for root in self.roots:
            try:
                os.listdir(root)
                states.append(AVAILABLE)
            except FileNotFoundError:
                states.append(NOT_FOUND)
            except PermissionError:
                states.append(NEEDS_FDA)
        if AVAILABLE in states:
            return AVAILABLE
        return NEEDS_FDA if NEEDS_FDA in states else NOT_FOUND

    def candidates(self, cloud_only: list | None = None,
                   now: float | None = None) -> list[tuple[Path, float]]:
        """(path, change time) of each document. One dated further ahead than FUTURE_SLACK (a
        wrong clock) waits until its time; otherwise it would push the cursor past every
        document to come."""
        now = time.time() if now is None else now
        seen: dict[Path, float] = {}
        for root in self.roots:
            for path, st in walk(root, cloud_only=cloud_only):
                if changed_at(st) <= now + FUTURE_SLACK:
                    seen[path] = changed_at(st)
        if cloud_only is not None:
            cloud_only[:] = [(p, st) for p, st in cloud_only if changed_at(st) <= now + FUTURE_SLACK]
        return list(seen.items())

    def read(self, cursor: str | None) -> Batch:
        now = time.time() if self.now is None else self.now
        cloud: list[tuple[Path, os.stat_result]] = []
        files = self.candidates(cloud, now)
        since = None if cursor is None else float(cursor)
        if since is None:
            # First run: the newest files matter most. The cursor jumps to the newest
            # timestamp, so older files beyond the cap are intentionally never read.
            chosen = sorted(files, key=lambda f: f[1], reverse=True)[: self.limit]
            new_cursor = max((t for _, t in files), default=None)
            complete = True
        else:
            fresh = sorted((f for f in files if f[1] > since), key=lambda f: f[1])
            chosen = take(fresh, self.limit)
            new_cursor = chosen[-1][1] if chosen else since
            complete = len(chosen) == len(fresh)
        times = {(st.st_dev, st.st_ino): changed_at(st) for _, st in cloud}.values()
        new_cursor, left = pass_cloud_only(times, since, new_cursor, complete)
        new_cursor = settle(new_cursor, now)
        notes = cloud_note(left, "document")
        if new_cursor is None:
            return Batch([], cursor, notes)

        items, blocked = [], 0
        for path, changed in chosen:
            try:
                text = _tidy(read_text(path))
            except PermissionError:
                blocked += 1             # macOS privacy protection: said in the summary
                continue
            except OSError:
                continue                 # unreadable (vanished, broken): skip just this file
            if len(text) < MIN_CHARS:
                continue
            items.append(Item(
                source=self.name,
                key=str(path),
                kind="file",
                title=path.name,
                text=clip(text),
                ts=changed,
                meta={"path": str(path), "ext": path.suffix.lower()},
            ))
        return Batch(items, repr(new_cursor), notes + blocked_note(blocked, "document"))
