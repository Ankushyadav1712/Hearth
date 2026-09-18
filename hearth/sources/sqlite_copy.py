"""Read an app's SQLite database without touching it.

The database and its -wal/-shm companions are copied into a private temp directory, opened
there, and deleted as soon as the caller is done, so a plaintext copy never lingers and the live
database (which the owning app may be writing) is never locked or modified.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .base import NEEDS_FDA, NOT_FOUND, SourceUnavailable, probe


@contextmanager
def open_copy(path: Path) -> Iterator[sqlite3.Connection]:
    status = probe(path)
    if status != "available":
        raise SourceUnavailable(status, str(path))
    tmp = Path(tempfile.mkdtemp(prefix="hearth-"))  # mkdtemp is mode 0700
    try:
        dst = tmp / path.name
        try:
            shutil.copy2(path, dst)
            for suffix in ("-wal", "-shm"):
                side = path.with_name(path.name + suffix)
                if side.exists():
                    shutil.copy2(side, tmp / side.name)
        except PermissionError as e:
            raise SourceUnavailable(NEEDS_FDA, str(path)) from e
        except FileNotFoundError as e:
            raise SourceUnavailable(NOT_FOUND, str(path)) from e
        conn = sqlite3.connect(dst)
        conn.row_factory = sqlite3.Row
        # One badly encoded row must not make a whole source unreadable (or put its text into
        # an error message): undecodable bytes become U+FFFD.
        conn.text_factory = lambda b: b.decode("utf-8", "replace")
        try:
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None
