"""Apple Notes source (NoteStore.sqlite).

Note bodies are gzip-compressed protobuf: NoteStoreProto.document(2).note(3).note_text(2).
Locked (password-protected) notes, deleted notes and notes in Recently Deleted are skipped.
"""

from __future__ import annotations

import gzip
import zlib
from pathlib import Path

from .. import config
from .base import Batch, Item, Source, SourceUnavailable, apple_time, clip, probe, to_apple_time
from .sqlite_copy import columns, open_copy

STORE = "Library/Group Containers/group.com.apple.notes/NoteStore.sqlite"
MAX_NOTES = 1000
ATTACHMENT_CHAR = "￼"


# --- minimal protobuf reader ----------------------------------------------------------------


class ProtoError(ValueError):
    pass


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(buf):
            raise ProtoError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ProtoError("varint too long")


def fields(buf: bytes) -> list[tuple[int, int, bytes | int]]:
    """Decode one protobuf message into (field_number, wire_type, value) tuples."""
    out = []
    pos = 0
    while pos < len(buf):
        key, pos = _varint(buf, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, pos = _varint(buf, pos)
        elif wire == 1:
            val, pos = buf[pos:pos + 8], pos + 8
        elif wire == 2:
            length, pos = _varint(buf, pos)
            if pos + length > len(buf):
                raise ProtoError("truncated field")
            val, pos = buf[pos:pos + length], pos + length
        elif wire == 5:
            val, pos = buf[pos:pos + 4], pos + 4
        else:
            raise ProtoError(f"unsupported wire type {wire}")
        out.append((num, wire, val))
    return out


def _first(buf: bytes, number: int) -> bytes | None:
    for num, wire, val in fields(buf):
        if num == number and wire == 2:
            return val
    return None


def note_text(data: bytes | None) -> str | None:
    """Extract plain text from a ZICNOTEDATA.ZDATA blob; None if it can't be decoded."""
    if not data:
        return None
    try:
        raw = gzip.decompress(data) if data[:2] == b"\x1f\x8b" else zlib.decompress(data)
        doc = _first(raw, 2)
        note = _first(doc, 3) if doc is not None else None
        text = _first(note, 2) if note is not None else None
    except (OSError, zlib.error, EOFError, ProtoError):
        return None
    if text is None:
        return None
    return text.decode("utf-8", errors="replace").replace(ATTACHMENT_CHAR, "").strip()


# --- source ---------------------------------------------------------------------------------


class NotesSource(Source):
    name = "notes"

    def __init__(self, cfg: config.SourceConfig, path: Path | None = None):
        self.path = path or config.home_dir() / STORE

    def status(self) -> str:
        return probe(self.path)

    def read(self, cursor: str | None) -> Batch:
        since = float(cursor) if cursor else None
        with open_copy(self.path) as conn:
            rows = self._rows(conn, since)
        items = []
        newest = since
        for r in rows:
            ts = apple_time(r["modified"])
            if ts is None:
                continue
            newest = ts if newest is None else max(newest, ts)
            text = note_text(r["data"])
            if not text:
                continue
            title = (r["title"] or text.split("\n", 1)[0])[:120].strip() or "Untitled note"
            items.append(Item(
                source=self.name,
                key=str(r["pk"]),
                kind="note",
                title=title,
                text=clip(text),
                ts=ts,
                meta={"folder": r["folder"]} if r["folder"] else {},
            ))
        return Batch(items, repr(newest) if newest is not None else cursor)

    def _rows(self, conn, since: float | None):
        cols = columns(conn, "ZICCLOUDSYNCINGOBJECT")
        needed = {"ZTITLE1", "ZMODIFICATIONDATE1"}
        if not needed <= cols:
            raise SourceUnavailable("unsupported Notes database", "missing note columns")

        where = ["n.ZTITLE1 IS NOT NULL OR d.ZDATA IS NOT NULL"]
        if "ZISPASSWORDPROTECTED" in cols:
            where.append("COALESCE(n.ZISPASSWORDPROTECTED, 0) = 0")
        if "ZMARKEDFORDELETION" in cols:
            where.append("COALESCE(n.ZMARKEDFORDELETION, 0) = 0")
        folder_join, folder_col = "", "NULL"
        if "ZFOLDER" in cols and "ZTITLE2" in cols:
            folder_join = "LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK = n.ZFOLDER"
            folder_col = "f.ZTITLE2"
            if "ZFOLDERTYPE" in cols:
                where.append("COALESCE(f.ZFOLDERTYPE, 0) != 1")  # 1 = Recently Deleted
        args: list = []
        if since is not None:
            where.append("n.ZMODIFICATIONDATE1 > ?")
            args.append(to_apple_time(since))

        sql = f"""
            SELECT n.Z_PK AS pk, n.ZTITLE1 AS title, n.ZMODIFICATIONDATE1 AS modified,
                   d.ZDATA AS data, {folder_col} AS folder
            FROM ZICCLOUDSYNCINGOBJECT n
            JOIN ZICNOTEDATA d ON d.ZNOTE = n.Z_PK
            {folder_join}
            WHERE {' AND '.join(f'({w})' for w in where)}
            ORDER BY n.ZMODIFICATIONDATE1 DESC
            LIMIT {MAX_NOTES}
        """
        return list(conn.execute(sql, args))
