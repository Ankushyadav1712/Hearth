"""Apple Reminders source (the Reminders app's Core Data stores).

Reminders keeps one SQLite store per account under Container_v1/Stores (Data-<UUID>.sqlite), and
every store is read. One item per reminder: every open reminder, plus reminders completed within
the last `days`. Skipped: reminders marked for deletion, reminders in a list marked for deletion or
under a deleted parent reminder, and reminders in an account that is deleted or switched off.

Titles and notes are plain text (ZTITLE, ZNOTES) and also gzip-compressed documents
(ZTITLEDOCUMENT, ZNOTESDOCUMENT) in the same format as Apple Notes bodies. The documents are only
decoded when the text column is empty.
"""

from __future__ import annotations

import fnmatch
import sqlite3
import time
import uuid
from pathlib import Path

from .. import config
from .base import (AVAILABLE, NEEDS_FDA, NOT_FOUND, Batch, Item, Source, SourceUnavailable,
                   apple_time, clip, probe, sane_ts, to_apple_time)
from .notes import note_text
from .sqlite_copy import columns, has_table, open_copy

STORES = "Library/Group Containers/group.com.apple.reminders/Container_v1/Stores"
STORE_PATTERN = "Data-*.sqlite"
MAX_REMINDERS = 2000          # per store: open reminders first, then the most recently changed
LINE_CHARS = 300
TITLE_CHARS = 120
NOTES_CHARS = 4000
UNSUPPORTED = "unsupported Reminders database"

REMINDER_COLUMNS = {"Z_PK", "ZLIST", "ZCOMPLETED", "ZMARKEDFORDELETION"}
TITLE_COLUMNS = {"ZTITLE", "ZTITLEDOCUMENT"}      # at least one
LIST_COLUMNS = {"Z_PK", "ZNAME", "ZMARKEDFORDELETION"}
ACCOUNT_FLAGS = ("ZINACTIVE", "ZMARKEDFORDELETION")


def field_text(value, document) -> str:
    """A title or notes field: the text column, else the decoded document blob, else ""."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(document, bytes):
        return note_text(document) or ""
    return ""


def identifier(value, pk: int) -> str:
    """ZIDENTIFIER is a 16-byte UUID blob in real stores; fall back to the row id."""
    if isinstance(value, bytes) and len(value) == 16:
        return str(uuid.UUID(bytes=value)).upper()
    if isinstance(value, bytes) and value:
        return value.hex()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return str(pk)


def priority(value) -> str:
    """Reminders uses iCalendar priorities: 1-4 high, 5 medium, 6-9 low, 0 none."""
    if not isinstance(value, int) or not 1 <= value <= 9:
        return ""
    return "high" if value < 5 else "medium" if value == 5 else "low"


def local_time(fmt: str, ts: float, utc: bool = False) -> str:
    """strftime for a Unix time; "" for a value no calendar can show."""
    try:
        return time.strftime(fmt, time.gmtime(ts) if utc else time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return ""


def due_text(ts: float, all_day: bool, floating: bool) -> str:
    """How a due date reads ("" if it can't be shown).

    Timed reminders are shown in local time. All-day and floating (no time zone) dates are
    wall-clock values that Reminders stores as UTC, so they are shown in UTC to keep the day and
    hour from shifting. An all-day date that isn't at UTC midnight was stored at local midnight
    instead, so it's shown in local time.
    """
    if all_day:
        day = local_time("%a %Y-%m-%d", ts, utc=ts % 86400 == 0)
        return f"{day} (all day)" if day else ""
    return local_time("%a %Y-%m-%d %H:%M", ts, utc=floating)


def one_line(text: str) -> str:
    return " ".join(text.split())


class RemindersSource(Source):
    name = "reminders"

    def __init__(self, cfg: config.SourceConfig, path: Path | None = None,
                 now: float | None = None):
        self.path = path or config.home_dir() / STORES     # the Stores folder
        self.days = cfg.days
        self.now = now

    def stores(self) -> list[Path]:
        """The store files, sorted. Raises SourceUnavailable when there are none to read."""
        try:
            found = sorted(p for p in self.path.iterdir()
                           if fnmatch.fnmatchcase(p.name, STORE_PATTERN) and p.is_file())
        except (FileNotFoundError, NotADirectoryError) as e:
            raise SourceUnavailable(NOT_FOUND, str(self.path)) from e
        except PermissionError as e:
            raise SourceUnavailable(NEEDS_FDA, str(self.path)) from e
        if not found:
            raise SourceUnavailable(NOT_FOUND, str(self.path))
        return found

    def status(self) -> str:
        try:
            states = {probe(p) for p in self.stores()}
        except SourceUnavailable as e:
            return e.status
        if NEEDS_FDA in states:
            return NEEDS_FDA
        return AVAILABLE if AVAILABLE in states else NOT_FOUND

    def read(self, cursor: str | None) -> Batch:
        """Every run returns the full current set; the pipeline skips unchanged items."""
        now = time.time() if self.now is None else self.now
        cutoff = to_apple_time(now - self.days * 86400)
        items = []
        for store in self.stores():
            try:
                with open_copy(store) as conn:
                    rows = self._rows(conn, cutoff)
            except SourceUnavailable as e:
                if e.status == NOT_FOUND:
                    continue            # the store went away (account removed) since listing
                raise
            except sqlite3.DatabaseError as e:
                raise SourceUnavailable(UNSUPPORTED, f"{store.name}: {type(e).__name__}") from e
            for r in rows:
                try:
                    item = self._item(store.stem, r, now)
                except (TypeError, ValueError, OverflowError, OSError):
                    continue            # one malformed row must not hide every other reminder
                if item:
                    items.append(item)
        return Batch(items, None)

    def _rows(self, conn: sqlite3.Connection, cutoff: float) -> list[sqlite3.Row]:
        for table in ("ZREMCDREMINDER", "ZREMCDBASELIST"):
            if not has_table(conn, table):
                raise SourceUnavailable(UNSUPPORTED, f"missing {table}")
        rc = columns(conn, "ZREMCDREMINDER")
        if not REMINDER_COLUMNS <= rc or not TITLE_COLUMNS & rc:
            raise SourceUnavailable(UNSUPPORTED, "missing reminder columns")
        if not LIST_COLUMNS <= columns(conn, "ZREMCDBASELIST"):
            raise SourceUnavailable(UNSUPPORTED, "missing list columns")

        def col(name: str, alias: str = "r") -> str:
            return f"{alias}.{name}" if name in rc else "NULL"

        # A reminder without a list (ZLIST NULL or dangling) isn't shown by the app: inner join.
        joins = ["JOIN ZREMCDBASELIST l ON l.Z_PK = r.ZLIST"]
        where = [
            "COALESCE(r.ZMARKEDFORDELETION, 0) = 0",
            "COALESCE(l.ZMARKEDFORDELETION, 0) = 0",
            "COALESCE(r.ZCOMPLETED, 0) = 0 OR "
            f"COALESCE({col('ZCOMPLETIONDATE')}, {col('ZLASTMODIFIEDDATE')}) >= ?",
        ]
        parent_title = parent_doc = "NULL"
        if "ZPARENTREMINDER" in rc:
            joins.append("LEFT JOIN ZREMCDREMINDER p ON p.Z_PK = r.ZPARENTREMINDER")
            where.append("COALESCE(p.ZMARKEDFORDELETION, 0) = 0")
            parent_title, parent_doc = col("ZTITLE", "p"), col("ZTITLEDOCUMENT", "p")
        if "ZACCOUNT" in rc and has_table(conn, "ZREMCDOBJECT"):
            flags = [f for f in ACCOUNT_FLAGS if f in columns(conn, "ZREMCDOBJECT")]
            if flags:
                joins.append("LEFT JOIN ZREMCDOBJECT a ON a.Z_PK = r.ZACCOUNT")
                where += [f"COALESCE(a.{f}, 0) = 0" for f in flags]
        floating = "(r.ZTIMEZONE IS NULL OR r.ZTIMEZONE = '')" if "ZTIMEZONE" in rc else "0"

        sql = f"""
            SELECT r.Z_PK AS pk, {col('ZIDENTIFIER')} AS ident,
                   {col('ZTITLE')} AS title, {col('ZTITLEDOCUMENT')} AS title_doc,
                   {col('ZNOTES')} AS notes, {col('ZNOTESDOCUMENT')} AS notes_doc,
                   {col('ZDUEDATE')} AS due, {col('ZALLDAY')} AS all_day, {floating} AS floating,
                   r.ZCOMPLETED AS completed, {col('ZCOMPLETIONDATE')} AS completion,
                   {col('ZCREATIONDATE')} AS created, {col('ZLASTMODIFIEDDATE')} AS modified,
                   {col('ZFLAGGED')} AS flagged, {col('ZPRIORITY')} AS priority,
                   l.ZNAME AS list, {parent_title} AS parent_title, {parent_doc} AS parent_doc
            FROM ZREMCDREMINDER r
            {' '.join(joins)}
            WHERE {' AND '.join(f'({w})' for w in where)}
            ORDER BY COALESCE(r.ZCOMPLETED, 0),
                     COALESCE({col('ZLASTMODIFIEDDATE')}, {col('ZCREATIONDATE')}) DESC, r.Z_PK
            LIMIT {MAX_REMINDERS}
        """
        return list(conn.execute(sql, (cutoff,)))

    def _item(self, store: str, r: sqlite3.Row, now: float) -> Item | None:
        notes = field_text(r["notes"], r["notes_doc"])
        title = one_line(field_text(r["title"], r["title_doc"]) or notes.split("\n", 1)[0])
        if not title:
            return None                 # an empty reminder: nothing to read
        completed = bool(r["completed"])
        due = apple_time(r["due"])
        list_name = one_line(field_text(r["list"], None))
        parent = one_line(field_text(r["parent_title"], r["parent_doc"]))

        # Cap the one-line fields, so a huge title can't push Due/Completed out of the text.
        title, parent, list_name = (v if len(v) <= LINE_CHARS else v[:LINE_CHARS - 1] + "…"
                                    for v in (title, parent, list_name))
        lines = [f"Reminder: {title}"]
        if list_name:
            lines.append(f"List: {list_name}")
        if due is not None and (when := due_text(due, bool(r["all_day"]), bool(r["floating"]))):
            lines.append(f"Due: {when}")
        if r["flagged"]:
            lines.append("Flagged: yes")
        if level := priority(r["priority"]):
            lines.append(f"Priority: {level}")
        if parent:
            lines.append(f"Subtask of: {parent}")
        if completed:
            done = apple_time(r["completion"])
            day = local_time("%a %Y-%m-%d", done) if done is not None else ""
            lines.append(f"Completed: {day or 'yes'}")
        if notes:
            lines.append(f"Notes: {clip(notes, NOTES_CHARS)}")

        ts = next((t for t in (due, apple_time(r["modified"]), apple_time(r["created"]),
                               apple_time(r["completion"])) if sane_ts(t)), now)
        return Item(
            source=self.name,
            key=f"{store}:{identifier(r['ident'], r['pk'])}",
            kind="reminder",
            title=title[:TITLE_CHARS].strip(),
            text=clip("\n".join(lines)),
            ts=ts,
            meta={"completed": completed, "list": list_name, "due": due},
        )
