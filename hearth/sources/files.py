"""Files source: plain text, Markdown, PDF and Word documents from chosen folders.

Change detection uses max(mtime, ctime): ctime moves when a file is copied, downloaded or moved
into a folder, so an old document that just arrived is still treated as new. Code projects,
hidden folders and dependency trees are skipped entirely.
"""

from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from .. import config
from .base import AVAILABLE, NEEDS_FDA, NOT_FOUND, Batch, Item, Source, clip

TEXT_EXTS = {".txt", ".md", ".markdown"}
DOC_EXTS = TEXT_EXTS | {".pdf", ".docx"}
MAX_BYTES = 25 * 1024 * 1024
MAX_DEPTH = 3
PDF_PAGES = 5
MIN_CHARS = 20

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


def walk(root: Path, max_depth: int = MAX_DEPTH):
    """Yield (path, stat) for candidate documents under root."""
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
                if Path(e.name).suffix.lower() not in DOC_EXTS:
                    continue
                st = e.stat(follow_symlinks=False)
                if 0 < st.st_size <= MAX_BYTES:
                    yield Path(e.path), st
            except OSError:
                continue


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

    def __init__(self, cfg: config.SourceConfig):
        self.roots = [config.expand(p) for p in cfg.paths]
        self.limit = cfg.max_files_per_run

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

    def candidates(self) -> list[tuple[Path, float]]:
        seen: dict[Path, float] = {}
        for root in self.roots:
            for path, st in walk(root):
                seen[path] = changed_at(st)
        return list(seen.items())

    def read(self, cursor: str | None) -> Batch:
        files = self.candidates()
        if not files:
            return Batch([], cursor)
        if cursor is None:
            # First run: the newest files matter most. The cursor jumps to the newest
            # timestamp, so older files beyond the cap are intentionally never read.
            chosen = sorted(files, key=lambda f: f[1], reverse=True)[: self.limit]
            new_cursor = max(t for _, t in files)
        else:
            since = float(cursor)
            fresh = sorted((f for f in files if f[1] > since), key=lambda f: f[1])
            chosen = fresh[: self.limit]
            new_cursor = chosen[-1][1] if chosen else since

        items = []
        for path, changed in chosen:
            try:
                text = _tidy(read_text(path))
            except OSError:
                continue                 # unreadable (permissions, vanished): skip just this file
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
        return Batch(items, repr(new_cursor))
