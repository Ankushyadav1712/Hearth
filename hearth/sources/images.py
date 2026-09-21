"""Images source: screenshots and photographed documents from chosen folders.

Apple's on-device text recognition (hearth/ocr.py) reads the text in each image, all chosen images
in one batch. An image with little text (a photo, a diagram) is described by the local vision
model instead (hearth/vision.py) when one is configured and pulled; otherwise it is passed over.
Nothing leaves the Mac.

Candidates and change detection work like the files source: the same walker (code projects,
hidden folders and dependency trees skipped), max(mtime, ctime) as the change time, the newest
images on the first run and the oldest new ones after that. Tiny files (icons, thumbnails),
anything under ~/Library (app caches) and files iCloud keeps only online are skipped; opening
one of those would download it.

Images are always handled oldest first, so when text recognition gives up part-way the cursor
can stop just before the first image it didn't read, and the next run starts there.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

from .. import config
from ..ocr import (MISSING, NO_ACCESS, NOT_DOWNLOADED, SKIPPED, OcrEngine, OcrResult,
                   OcrUnavailable)
from ..vision import VisionDescriber
from .base import AVAILABLE, NEEDS_FDA, NOT_FOUND, Batch, Item, Source, SourceUnavailable, clip
from .files import (blocked_note, changed_at, cloud_note, pass_cloud_only, settle, take,
                    walk)

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".heic", ".heif", ".webp", ".gif", ".tif",
                        ".tiff"})
MAX_BYTES = 30 * 1024 * 1024
MIN_BYTES = 10 * 1024           # smaller files are icons, thumbnails and emoji
MIN_TEXT_CHARS = 25             # fewer letters and digits than this counts as "little text"
MAX_TEXT_CHARS = 6000
MAX_DESCRIPTION_CHARS = 1000
FUTURE_SLACK = 600              # a change time further ahead than this waits until it's due
NOT_THERE = frozenset({MISSING, NO_ACCESS, NOT_DOWNLOADED})   # no use asking the vision model

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def marks(cursor: str | None) -> tuple[float | None, float | None]:
    """Where this source has got to: the newest image read, and how far back it has reached.

    A cursor written before there were two marks is a single time, and says nothing about how
    far back the source had been. Reaching back therefore starts from that time, so a few
    images that were already read are read once more and recognised as unchanged.
    """
    if not cursor:
        return None, None
    try:
        data = json.loads(cursor)
    except ValueError:
        data = None
    if isinstance(data, dict):
        since, back = data.get("since"), data.get("back")
        return (float(since) if isinstance(since, (int, float)) else None,
                float(back) if isinstance(back, (int, float)) else None)
    try:
        return float(cursor), float(cursor)
    except ValueError:
        return None, None


def dump_marks(since: float | None, back: float | None) -> str:
    return json.dumps({"since": since, "back": back})


def meaningful_chars(text: str) -> int:
    """Letters and digits: OCR of a photo often finds only stray marks like '|' or '-'."""
    return sum(ch.isalnum() for ch in text)


def _line(text: str) -> str:
    return " ".join(_CONTROL.sub(" ", text).split())


def tidy(text: str) -> str:
    """One recognised line per line, spaces collapsed, blank lines dropped."""
    lines = (_line(line) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _inside(path: Path, folder: Path) -> bool:
    """Is path the folder or somewhere under it? Case-insensitive, like the Mac's disk."""
    p, f = (os.path.normpath(x).casefold() for x in (path, folder))
    return p == f or p.startswith(f.rstrip(os.sep) + os.sep)


def _in_library(root: Path, library: Path) -> bool:
    """Under ~/Library as written, or once symlinks (and a relative path) are resolved."""
    return _inside(root, library) or _inside(Path(os.path.realpath(root)),
                                             Path(os.path.realpath(library)))


def _folder(path: Path, root: Path) -> str:
    """The image's folder, starting at the root's own name: "Desktop" or "Documents/Scans"."""
    name = root.name or str(root)
    try:
        rel = path.parent.relative_to(root)
    except ValueError:
        return name
    return name if rel == Path(".") else f"{name}/{rel.as_posix()}"


class ImagesSource(Source):
    name = "images"

    def __init__(self, cfg: config.SourceConfig, ocr: OcrEngine | None = None,
                 vision: VisionDescriber | None = None, now: float | None = None):
        library = config.home_dir() / "Library"
        roots = [config.expand(p) for p in cfg.paths]
        self.roots = [r for r in roots if not _in_library(r, library)]
        self.library_roots = len(roots) - len(self.roots)
        self.limit = max(0, cfg.max_items)
        self.ocr = ocr if ocr is not None else OcrEngine()
        self.vision = vision
        self.now = now
        self.stats: Counter = Counter()     # counts from the last read; never names or text
        self._vision_ok: bool | None = None
        self._cloud: list[float] = []

    @classmethod
    def from_config(cls, cfg: config.Config) -> "ImagesSource":
        vision = VisionDescriber(cfg.local) if cfg.local.vision_model.strip() else None
        return cls(cfg.source("images"), ocr=OcrEngine(), vision=vision)

    def status(self) -> str:
        """Whether the folders can be listed. Text recognition is checked only when reading."""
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
            except OSError:
                states.append(NOT_FOUND)
        if AVAILABLE in states:
            return AVAILABLE
        return NEEDS_FDA if NEEDS_FDA in states else NOT_FOUND

    def candidates(self, now: float | None = None) -> list[tuple[Path, float, Path]]:
        """(path, change time, root) for each image worth a look; the rest are counted. The
        change times of images iCloud keeps online are kept in self._cloud."""
        now = (time.time() if self.now is None else self.now) if now is None else now
        found: dict[tuple[int, int], tuple[Path, float, Path]] = {}
        cloud: dict[tuple[int, int], float] = {}
        for root in self.roots:
            cloud_only: list[tuple[Path, os.stat_result]] = []
            for path, st in walk(root, exts=IMAGE_EXTS, max_bytes=MAX_BYTES,
                                 cloud_only=cloud_only):
                # One file seen twice (overlapping roots, a different case, a symlinked root,
                # a hard link) is one image: the first root wins.
                if (st.st_dev, st.st_ino) in found:
                    continue
                if st.st_size < MIN_BYTES:
                    self.stats["tiny"] += 1
                    continue
                changed = changed_at(st)
                if changed > now + FUTURE_SLACK:
                    # A wrong clock (or a zip from a time zone ahead) would move the cursor
                    # past every image to come; this one waits until its time has come.
                    self.stats["future"] += 1
                    continue
                found[(st.st_dev, st.st_ino)] = (path, changed, root)
            for _, st in cloud_only:
                if st.st_size >= MIN_BYTES and changed_at(st) <= now + FUTURE_SLACK:
                    cloud[(st.st_dev, st.st_ino)] = changed_at(st)
        self._cloud = list(cloud.values())
        return list(found.values())

    def read(self, cursor: str | None) -> Batch:
        self.stats = Counter(library_roots=self.library_roots)
        self._vision_ok = None
        since, back = marks(cursor)
        if back is None and since is not None:
            # A run once moved the forward mark without reading anything (images that were only
            # in iCloud, say). Without this, there would be no mark to reach back from and
            # everything older would stay out of reach.
            back = since
        now = time.time() if self.now is None else self.now
        images = self.candidates(now)
        self.stats["candidates"] = len(images)
        first_run = since is None
        if first_run:
            # First run: the newest images matter most, so they are read first. The rest are
            # reached a slice at a time by the runs that follow.
            # `take` again: the cap must not land inside a group of images sharing a change
            # time, or the rest of that group would sit exactly on the mark below, out of
            # reach of both what comes after it and what reaches back below it.
            chosen = take(sorted(images, key=lambda f: f[1], reverse=True), self.limit)[::-1]
            final = max((t for _, t, _ in images), default=None)
            complete = True
        else:
            fresh = sorted((f for f in images if f[1] > since), key=lambda f: f[1])
            chosen = take(fresh, self.limit)
            final = chosen[-1][1] if chosen else since
            complete = len(chosen) == len(fresh)
        self.stats["chosen"] = len(chosen)
        items, stop = self._items(chosen) if chosen else ([], None)
        if stop is not None:
            # Text recognition gave up part-way: images from `stop` on weren't read. The cursor
            # stays below the first of them, so the next run starts there.
            first = chosen[stop][1]
            done = [t for _, t, _ in chosen[:stop] if t < first]
            final = max(done) if done else since
            self.stats["waiting"] = len(chosen) - stop
            complete = False
        final, self.stats["cloud_only"] = pass_cloud_only(self._cloud, since, final, complete)
        final = settle(final, now)
        read_now = chosen if stop is None else chosen[:stop]
        if first_run:
            # How far back this source has been is only ever what it really read. A first run
            # that recorded nothing starts over entirely, marks and all.
            back = None if final is None else min((t for _, t, _ in read_now), default=None)
        elif not chosen and back is not None:
            # Nothing new, so reach further back: the newest of the images never been to, read
            # from the newest down, so that what has been read stays in one piece.
            older = sorted((f for f in images if f[1] < back), key=lambda f: f[1], reverse=True)
            # `take` keeps images that share the last one's time together: the mark lands below
            # the whole group, and a group split in two would leave its tail behind for good.
            slice_ = take(older, self.limit)
            self.stats["chosen"] = len(slice_)
            items, stop = self._items(slice_) if slice_ else ([], None)
            reached = slice_ if stop is None else slice_[:stop]
            if stop is not None:
                # Text recognition gave up part-way. Anything sharing a time with the first
                # image it didn't reach waits too, so the mark stays above that whole group.
                boundary = slice_[stop][1]
                reached = [f for f in reached if f[1] > boundary]
                self.stats["waiting"] = len(slice_) - stop
            if reached:
                back = min(t for _, t, _ in reached)
        if back is not None:
            self.stats["behind"] = sum(1 for f in images if f[1] < back)
        if final is None and back is None:
            return Batch(items, cursor, self.notes())      # nothing read yet: start over
        return Batch(items, dump_marks(final if final is not None else since, back),
                     self.notes())

    def notes(self) -> list[str]:
        """Plain-language lines for the run summary: counts only, never names."""
        notes = cloud_note(self.stats["cloud_only"], "image")
        notes += blocked_note(self.stats["blocked"], "image")
        if n := self.stats["no_model"]:
            model = getattr(self.vision, "model", "") or "gemma3:4b"
            how = ("image descriptions are off ([llm.local] vision_model is empty)"
                   if self.vision is None else
                   f"`ollama pull {model}` lets Hearth describe new ones")
            notes.append(f"{n} image(s) had too little text to read; {how}.")
        if n := self.stats["undescribed"]:
            notes.append(f"{n} image(s) couldn't be read or described.")
        if n := self.stats["waiting"]:
            notes.append(f"text recognition stopped early; {n} image(s) will be read next run.")
        if n := self.stats["behind"]:
            notes.append(f"{n} older image(s) still to catch up: the next run reaches further "
                         "back.")
        return notes

    def _items(self, chosen: list[tuple[Path, float, Path]]) -> tuple[list[Item], int | None]:
        """Items for the chosen images, and the index of the first one text recognition
        didn't get to (None if it read them all)."""
        try:
            results = self.ocr.recognize([path for path, _, _ in chosen])
        except OcrUnavailable as e:
            if not self._vision_ready():
                raise SourceUnavailable("OCR unavailable", str(e) or type(e).__name__) from e
            self.stats["ocr_unavailable"] = 1
            results = {}                     # every image goes to the vision model

        items = []
        for index, (path, changed, root) in enumerate(chosen):
            result = results.get(path) or OcrResult("", 0.0)
            if result.error == SKIPPED:
                return items, index          # not read yet: this and the rest wait
            if result.error:
                self.stats["ocr_errors"] += 1
            text = tidy(result.text or "")
            if meaningful_chars(text) >= MIN_TEXT_CHARS:
                body, method = f"Text in the image:\n{clip(text, MAX_TEXT_CHARS)}", "ocr"
            else:
                description = None if result.error in NOT_THERE else self._describe(path)
                if description is None:
                    unusable = self.vision is None or getattr(self.vision, "unusable", None)
                    if result.error == NO_ACCESS:
                        self.stats["blocked"] += 1
                    elif unusable and result.error not in NOT_THERE:
                        self.stats["no_model"] += 1
                    else:
                        self.stats["undescribed"] += 1
                    continue
                body, method = f"Description: {description}", "vision"
            self.stats[method] += 1
            name = _line(path.name)
            model = getattr(self.vision, "model", "")
            items.append(Item(
                source=self.name,
                key=str(path),
                kind="image",
                title=name,
                text=f"Image: {name}\nFolder: {_line(_folder(path, root))}\n{body}",
                ts=changed,
                meta={"path": str(path), "method": method},
                # A description is written afresh on every read and its wording can vary, so
                # the image itself (and the model) says whether it changed.
                identity=(f"image described by {model}: {path} changed {changed!r}"
                          if method == "vision" else None),
            ))
        return items, None

    def _vision_ready(self) -> bool:
        """Is a vision model configured and pulled? Asked at most once per read, and only
        when an image needs it."""
        if self.vision is None:
            return False
        if self._vision_ok is None:
            ok, _reason = self.vision.available()
            self._vision_ok = bool(ok)
        return self._vision_ok

    def _describe(self, path: Path) -> str | None:
        if self.vision is None:
            return None
        try:
            # Every image with little text is offered to the model: a model that isn't pulled
            # answers at once after the first try (the describer remembers), and when Ollama
            # is down LocalLLMError propagates, so the run stops as model-down and the cursor
            # stays put rather than passing these images over for good.
            text = self.vision.describe(path)
        except (OSError, subprocess.SubprocessError):
            return None                      # this file only: vanished, unreadable, unconvertible
        text = _line(text or "")
        if not text:
            return None
        if len(text) > MAX_DESCRIPTION_CHARS:
            text = text[:MAX_DESCRIPTION_CHARS].rstrip() + "…"
        return text
