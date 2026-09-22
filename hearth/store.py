"""SQLite state store (~/.hearth/state.db, mode 0600).

Holds only derived, redacted data: summaries, cards, and logs. Raw source content is never
written here, and items judged sensitive store no text at all.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import config

SCHEMA_VERSION = 6

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS items (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL,
    source_key    TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    verdict       TEXT NOT NULL CHECK (verdict IN ('keep', 'junk', 'sensitive')),
    title         TEXT,
    summary       TEXT,
    topics        TEXT NOT NULL DEFAULT '[]',
    people        TEXT NOT NULL DEFAULT '[]',
    ts            REAL,
    processed_at  REAL NOT NULL,
    in_kb         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source, source_key)
);
CREATE INDEX IF NOT EXISTS items_verdict_ts ON items (verdict, ts);

CREATE TABLE IF NOT EXISTS pointers (
    source  TEXT PRIMARY KEY,
    cursor  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cards (
    id           INTEGER PRIMARY KEY,
    created_at   REAL NOT NULL,
    expires_at   REAL,
    title        TEXT NOT NULL,
    why          TEXT NOT NULL,
    sources      TEXT NOT NULL DEFAULT '[]',
    action_type  TEXT NOT NULL,
    params       TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'done', 'dismissed', 'failed', 'expired')),
    result       TEXT,
    fingerprint  TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS audit (
    id           INTEGER PRIMARY KEY,
    ts           REAL NOT NULL,
    card_id      INTEGER,
    action_type  TEXT NOT NULL,
    params       TEXT NOT NULL,
    outcome      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS egress (
    id                INTEGER PRIMARY KEY,
    ts                REAL NOT NULL,
    provider          TEXT NOT NULL,
    task              TEXT NOT NULL,
    bytes             INTEGER NOT NULL,
    redacted_preview  TEXT NOT NULL,
    sha256            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_access (
    id      INTEGER PRIMARY KEY,
    ts      REAL NOT NULL,
    client  TEXT NOT NULL,
    tool    TEXT NOT NULL,
    paths   TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    started_at  REAL NOT NULL,
    finished_at REAL,
    status      TEXT NOT NULL DEFAULT 'running',
    counters    TEXT NOT NULL DEFAULT '{}'
);
"""


SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS kb_notes (
    path        TEXT PRIMARY KEY,          -- relative to the knowledge-base folder
    kind        TEXT NOT NULL CHECK (kind IN ('index', 'topic', 'person')),
    name        TEXT NOT NULL,
    overview    TEXT,
    updated_at  REAL NOT NULL,
    deleted     INTEGER NOT NULL DEFAULT 0 -- the user deleted the file: never recreate it
);
"""

SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS topic_aliases (
    alias       TEXT PRIMARY KEY,          -- canonical() form of a merged topic name
    canonical   TEXT NOT NULL,             -- the broad theme it now belongs to
    created_at  REAL NOT NULL
);
"""

# v4 adds columns, which SQLite can't do "if not exists": _migrate adds only the missing ones.
# runs.origin: who started a run (nightly, manual, ingest, dashboard, menubar; '' = before v4);
# runs.pid: the process running it, so a run whose process died shows as interrupted;
# cards.claimed_at: when a card was claimed for firing, so one stuck mid-fire can be seen.
V4_COLUMNS = [("runs", "origin", "TEXT NOT NULL DEFAULT ''"), ("runs", "pid", "INTEGER"),
              ("cards", "claimed_at", "REAL")]
# Runs still marked running at the upgrade belong to processes from before it (killed without
# finishing): they were interrupted, whatever they're doing is over.
SCHEMA_V4 = "UPDATE runs SET status='interrupted' WHERE status='running';"

# A note's own words, so finding something doesn't mean reading every file in the knowledge
# base. `path` and `mtime` are carried but not indexed: the mtime says when the copy here went
# stale, which is how a note edited in Obsidian is noticed. Diacritics are folded by the
# tokeniser, the same way hearth/sidekick.py folds a query.
SCHEMA_V5 = """
CREATE VIRTUAL TABLE note_search USING fts5(
    path UNINDEXED, mtime UNINDEXED, name, body,
    tokenize='unicode61 remove_diacritics 2'
);
"""

# The same words again with case and accents already folded away, because folding them on every
# search is most of what a search costs. The index is rebuilt from the notes when this lands.
SCHEMA_V6 = """
DROP TABLE IF EXISTS note_search;
CREATE VIRTUAL TABLE note_search USING fts5(
    path UNINDEXED, mtime UNINDEXED, name, body,
    folded_name UNINDEXED, folded_body UNINDEXED,
    tokenize='unicode61 remove_diacritics 2'
);
"""

# MIGRATIONS[n] upgrades a database from version n-1 to n.
MIGRATIONS = {1: SCHEMA_V1, 2: SCHEMA_V2, 3: SCHEMA_V3, 4: SCHEMA_V4, 5: SCHEMA_V5,
              6: SCHEMA_V6}


# When an item became "news": its own date, but never later than when Hearth read it. Upcoming
# events and future due dates must not rank as the newest things in someone's life.
RECENCY = "MIN(COALESCE(ts, processed_at), processed_at)"


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or config.db_path()
        config.ensure_private_dir(self.path.parent)
        new = not self.path.exists()
        # check_same_thread=False + a lock: the MCP server runs tools in worker threads.
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self._lock = threading.RLock()
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        if new:
            os.chmod(self.path, config.FILE_MODE)
        self._migrate()

    def _migrate(self) -> None:
        """Bring the database up to SCHEMA_VERSION in one transaction: a crash half-way leaves
        it as it was, and processes opening it at the same moment wait for one another (the
        version is read again once the write lock is held)."""
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"state.db schema v{version} is newer than this Hearth (v{SCHEMA_VERSION})"
            )
        if version == SCHEMA_VERSION:
            return
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                version = self.conn.execute("PRAGMA user_version").fetchone()[0]
                for target in range(version + 1, SCHEMA_VERSION + 1):
                    if target == 4:
                        self._add_columns(V4_COLUMNS)
                    for statement in _statements(MIGRATIONS[target]):
                        self.conn.execute(statement)
                    self.conn.execute(f"PRAGMA user_version={target}")
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def _add_columns(self, wanted: list[tuple[str, str, str]]) -> None:
        for table, column, kind in wanted:
            have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    # --- pointers -------------------------------------------------------------------------

    def get_pointer(self, source: str) -> str | None:
        row = self.conn.execute("SELECT cursor FROM pointers WHERE source=?", (source,)).fetchone()
        return row["cursor"] if row else None

    def set_pointer(self, source: str, cursor: str) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO pointers (source, cursor) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET cursor=excluded.cursor",
                (source, cursor),
            )

    # --- items ----------------------------------------------------------------------------

    def refresh_ts(self, source: str, source_key: str, ts: float | None) -> None:
        """Update only an item's date (e.g. a series' next occurrence) when its text is
        unchanged, so it isn't judged again just because the calendar moved on."""
        with self.tx():
            self.conn.execute("UPDATE items SET ts=? WHERE source=? AND source_key=? "
                              "AND (ts IS NOT ? )", (ts, source, source_key, ts))

    def seen_hash(self, source: str, source_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT content_hash FROM items WHERE source=? AND source_key=?", (source, source_key)
        ).fetchone()
        return row["content_hash"] if row else None

    def upsert_item(
        self,
        *,
        source: str,
        source_key: str,
        content_hash: str,
        verdict: str,
        title: str | None = None,
        summary: str | None = None,
        topics: list[str] | None = None,
        people: list[str] | None = None,
        ts: float | None = None,
    ) -> None:
        # Invariant: sensitive and junk items keep no text, only their key and hash so they
        # aren't re-processed.
        if verdict != "keep":
            title = summary = None
            topics = people = []
        with self.tx():
            self.conn.execute(
                """INSERT INTO items
                   (source, source_key, content_hash, verdict, title, summary, topics, people,
                    ts, processed_at, in_kb)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                   ON CONFLICT(source, source_key) DO UPDATE SET
                     content_hash=excluded.content_hash, verdict=excluded.verdict,
                     title=excluded.title, summary=excluded.summary, topics=excluded.topics,
                     people=excluded.people, ts=excluded.ts,
                     processed_at=excluded.processed_at, in_kb=0""",
                (
                    source, source_key, content_hash, verdict, title, summary,
                    json.dumps(topics or []), json.dumps(people or []), ts, time.time(),
                ),
            )

    def kept_items(self, *, since: float | None = None, pending_kb: bool = False) -> list[dict]:
        """Kept items, oldest first by recency (see RECENCY): an upcoming event or a reminder
        due next month counts as recent from when Hearth read it, not as the newest item."""
        sql = f"SELECT *, {RECENCY} AS recency FROM items WHERE verdict='keep'"
        args: list[Any] = []
        if since is not None:
            sql += f" AND {RECENCY} >= ?"
            args.append(since)
        if pending_kb:
            sql += " AND in_kb=0"
        sql += f" ORDER BY {RECENCY}, id"
        return [_item(r) for r in self.conn.execute(sql, args)]

    def upcoming_items(self, after: float, limit: int) -> list[dict]:
        """Kept items dated in the future (events, due reminders), nearest first."""
        rows = self.conn.execute(
            f"SELECT *, {RECENCY} AS recency FROM items WHERE verdict='keep' AND ts > ? "
            "ORDER BY ts, id LIMIT ?", (after, limit))
        return [_item(r) for r in rows]

    def items_by_keys(self, source: str, keys: list[str]) -> list[dict]:
        found: list[dict] = []
        for n in range(0, len(keys), 500):
            part = keys[n:n + 500]
            rows = self.conn.execute(
                f"SELECT * FROM items WHERE source=? AND source_key IN ({','.join('?' * len(part))})",
                (source, *part))
            found += [_item(r) for r in rows]
        return found

    def remove_items(self, ids: list[int]) -> None:
        with self.tx():
            self.conn.executemany("DELETE FROM items WHERE id=?", [(i,) for i in ids])

    def expire_cards_citing(self, sources: list[str]) -> int:
        """Expire pending cards that cite any of these items ("source:id")."""
        wanted = set(sources)
        rows = self.conn.execute("SELECT id, sources FROM cards WHERE status='pending'").fetchall()
        stale = [r["id"] for r in rows if wanted & set(json.loads(r["sources"] or "[]"))]
        with self.tx():
            self.conn.executemany("UPDATE cards SET status='expired' WHERE id=?",
                                  [(i,) for i in stale])
        return len(stale)

    def clear_overviews(self, topic_names: set[str], index: str = "README.md") -> None:
        """Forget the written overviews of these topics and the index portrait, so the next
        knowledge-base build writes them afresh from the current entries only."""
        with self.tx():
            self.conn.executemany("UPDATE kb_notes SET overview=NULL WHERE kind='topic' AND name=?",
                                  [(n,) for n in topic_names])
            self.conn.execute("UPDATE kb_notes SET overview=NULL WHERE path=?", (index,))

    def mark_in_kb(self, ids: list[int]) -> None:
        with self.tx():
            self.conn.executemany("UPDATE items SET in_kb=1 WHERE id=?", [(i,) for i in ids])

    def verdict_counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT verdict, COUNT(*) n FROM items GROUP BY verdict")
        return {r["verdict"]: r["n"] for r in rows}

    def forget_kb(self) -> None:
        """Mark every kept item as not yet in the knowledge base (full rebuild)."""
        with self.tx():
            self.conn.execute("UPDATE items SET in_kb=0 WHERE verdict='keep'")

    # --- knowledge-base notes -------------------------------------------------------------

    def kb_notes(self, kind: str | None = None, include_deleted: bool = False) -> list[dict]:
        sql = "SELECT * FROM kb_notes WHERE 1=1"
        args: list[Any] = []
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if not include_deleted:
            sql += " AND deleted=0"
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY name", args)]

    def kb_note(self, path: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM kb_notes WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def save_kb_note(self, path: str, kind: str, name: str, overview: str | None) -> None:
        with self.tx():
            self.conn.execute(
                """INSERT INTO kb_notes (path, kind, name, overview, updated_at, deleted)
                   VALUES (?, ?, ?, ?, ?, 0)
                   ON CONFLICT(path) DO UPDATE SET kind=excluded.kind, name=excluded.name,
                     overview=COALESCE(excluded.overview, kb_notes.overview),
                     updated_at=excluded.updated_at, deleted=0""",
                (path, kind, name, overview, time.time()),
            )

    def mark_kb_deleted(self, path: str) -> None:
        with self.tx():
            self.conn.execute("UPDATE kb_notes SET deleted=1 WHERE path=?", (path,))

    # --- topic aliases (merges are stored, items are never rewritten) ---------------------

    def topic_aliases(self) -> dict[str, str]:
        return {r["alias"]: r["canonical"]
                for r in self.conn.execute("SELECT alias, canonical FROM topic_aliases")}

    def set_topic_aliases(self, mapping: dict[str, str]) -> None:
        now = time.time()
        with self.tx():
            self.conn.executemany(
                "INSERT INTO topic_aliases (alias, canonical, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(alias) DO UPDATE SET canonical=excluded.canonical, "
                "created_at=excluded.created_at",
                [(alias, canonical, now) for alias, canonical in mapping.items()],
            )

    def clear_topic_aliases(self) -> int:
        with self.tx():
            return self.conn.execute("DELETE FROM topic_aliases").rowcount

    # --- cards ----------------------------------------------------------------------------

    def add_card(
        self,
        *,
        title: str,
        why: str,
        action_type: str,
        params: dict,
        sources: list[str],
        fingerprint: str,
        expires_at: float | None = None,
    ) -> int | None:
        """Insert a pending card; returns None if an identical card already exists."""
        with self.tx():
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO cards
                   (created_at, expires_at, title, why, sources, action_type, params, fingerprint)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (time.time(), expires_at, title, why, json.dumps(sources), action_type,
                 json.dumps(params), fingerprint),
            )
        return cur.lastrowid if cur.rowcount else None

    def get_card(self, card_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        return _card(row) if row else None

    def list_cards(self, status: str | None = "pending", now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        with self.tx():
            self.conn.execute(
                "UPDATE cards SET status='expired' "
                "WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?",
                (now,),
            )
        if status:
            rows = self.conn.execute(
                "SELECT * FROM cards WHERE status=? ORDER BY created_at DESC", (status,)
            )
        else:
            rows = self.conn.execute("SELECT * FROM cards ORDER BY created_at DESC")
        return [_card(r) for r in rows]

    def set_card_status(self, card_id: int, status: str, result: str | None = None) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE cards SET status=?, result=COALESCE(?, result) WHERE id=?",
                (status, result, card_id),
            )

    def claim_card(self, card_id: int, params: dict | None = None) -> bool:
        """Take a pending card for firing. Exactly one caller can win: the menu, the dashboard
        and the CLI firing the same card at once run it once. With `params`, only if the card
        still holds exactly those (the ones that were checked and will run)."""
        sql = "UPDATE cards SET status='approved', claimed_at=? WHERE id=? AND status='pending'"
        args: list = [time.time(), card_id]
        if params is not None:
            sql += " AND params=?"
            args.append(json.dumps(params))
        with self.tx():
            cur = self.conn.execute(sql, args)
        return cur.rowcount == 1

    def retry_card(self, card_id: int, expires_at: float) -> bool:
        """Put a card that failed back in the waiting list (after fixing what stopped it),
        with at least `expires_at` to live: a card that failed days ago would otherwise be
        swept away as expired the moment it went back."""
        with self.tx():
            cur = self.conn.execute(
                "UPDATE cards SET status='pending', claimed_at=NULL, result=NULL, "
                "expires_at=MAX(COALESCE(expires_at, 0), ?) WHERE id=? AND status='failed'",
                (expires_at, card_id))
        return cur.rowcount == 1

    def release_card(self, card_id: int, expires_at: float) -> None:
        """Give back a claim that ran nothing (stopped before the action started), with at
        least `expires_at` to live: a card whose week had lapsed would otherwise be swept away
        as expired by the very next listing."""
        with self.tx():
            self.conn.execute("UPDATE cards SET status='pending', claimed_at=NULL, "
                              "expires_at=MAX(COALESCE(expires_at, 0), ?) "
                              "WHERE id=? AND status='approved'", (expires_at, card_id))

    def finish_card(self, card_id: int, status: str, result: str) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE cards SET status=?, result=? WHERE id=? AND status='approved'",
                (status, result, card_id))

    def dismiss_card(self, card_id: int, stuck_after: float) -> bool:
        """Dismiss a card that is waiting, failed or expired, or one claimed for firing longer
        ago than `stuck_after` seconds that never finished (the process died mid-fire). Never
        one that is running or done."""
        with self.tx():
            cur = self.conn.execute(
                "UPDATE cards SET status='dismissed' WHERE id=? AND "
                "(status IN ('pending', 'failed', 'expired') OR "
                "(status='approved' AND COALESCE(claimed_at, 0) < ?))",
                (card_id, time.time() - stuck_after))
        return cur.rowcount == 1

    def update_card_params(self, card_id: int, params: dict,
                           expected: dict | None = None) -> bool:
        """Replace a pending card's parameters; with `expected`, only if it still holds those
        (compare-and-swap: an edit never lands on a card someone else changed meanwhile)."""
        sql, args = "UPDATE cards SET params=? WHERE id=? AND status='pending'", [
            json.dumps(params), card_id]
        if expected is not None:
            sql += " AND params=?"
            args.append(json.dumps(expected))
        with self.tx():
            cur = self.conn.execute(sql, args)
        return cur.rowcount == 1

    # --- logs -----------------------------------------------------------------------------

    def log_audit(self, card_id: int | None, action_type: str, params: dict, outcome: str) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO audit (ts, card_id, action_type, params, outcome) VALUES (?,?,?,?,?)",
                (time.time(), card_id, action_type, json.dumps(params), outcome),
            )

    def log_egress(self, provider: str, task: str, nbytes: int, preview: str, sha256: str) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO egress (ts, provider, task, bytes, redacted_preview, sha256) "
                "VALUES (?,?,?,?,?,?)",
                (time.time(), provider, task, nbytes, preview, sha256),
            )

    def log_mcp(self, client: str, tool: str, paths: list[str]) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO mcp_access (ts, client, tool, paths) VALUES (?,?,?,?)",
                (time.time(), client, tool, json.dumps(paths)),
            )

    def recent(self, table: str, limit: int = 100) -> list[dict]:
        if table not in ("audit", "egress", "mcp_access", "runs"):
            raise ValueError(f"not a log table: {table}")
        rows = self.conn.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # --- runs -----------------------------------------------------------------------------

    def start_run(self, origin: str = "", pid: int | None = None) -> int:
        with self.tx():
            cur = self.conn.execute("INSERT INTO runs (started_at, origin, pid) VALUES (?, ?, ?)",
                                    (time.time(), origin, pid))
        return cur.lastrowid

    def record_run(self, origin: str, status: str, counters: dict) -> int:
        """A run that finished before it began (skipped on battery, or another run busy)."""
        self.mark_interrupted()
        now = time.time()
        with self.tx():
            cur = self.conn.execute(
                "INSERT INTO runs (started_at, finished_at, status, counters, origin, pid) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (now, now, status, json.dumps(counters), origin, os.getpid()))
        return cur.lastrowid

    def mark_interrupted(self, alive=None) -> int:
        """Runs still recorded as running whose process is gone (a crash, a kill, a logout)
        become 'interrupted'. `alive(pid)` is injectable for tests."""
        alive = alive or _pid_alive
        rows = self.conn.execute("SELECT id, pid FROM runs WHERE status='running'").fetchall()
        dead = [r["id"] for r in rows if not (r["pid"] and alive(r["pid"]))]
        with self.tx():
            self.conn.executemany(
                "UPDATE runs SET status='interrupted', finished_at=COALESCE(finished_at, ?) "
                "WHERE id=?", [(time.time(), i) for i in dead])
        return len(dead)

    def last_run(self, *, origin: str | None = None, finished_only: bool = True,
                 statuses: tuple[str, ...] | None = None,
                 exclude: tuple[str, ...] = ()) -> dict | None:
        """The run that finished last (a skip recorded while a long run was going is older
        than that run's end), optionally of one origin or with or without some statuses."""
        sql, args = "SELECT * FROM runs WHERE 1=1", []
        if origin is not None:
            sql += " AND origin=?"
            args.append(origin)
        if finished_only:
            sql += " AND finished_at IS NOT NULL"
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += list(statuses)
        if exclude:
            sql += f" AND status NOT IN ({','.join('?' * len(exclude))})"
            args += list(exclude)
        sql += " ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1"
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def running_runs(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM runs WHERE status='running' ORDER BY id")]

    def counts(self, now: float | None = None) -> dict[str, int]:
        one = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        now = time.time() if now is None else now
        waiting = self.conn.execute(
            "SELECT COUNT(*) FROM cards WHERE status='pending' "
            "AND (expires_at IS NULL OR expires_at >= ?)", (now,)).fetchone()[0]
        return {"cards": waiting,
                "kept": one("SELECT COUNT(*) FROM items WHERE verdict='keep'"),
                "notes": one("SELECT COUNT(*) FROM kb_notes WHERE deleted=0")}

    def finish_run(self, run_id: int, status: str, counters: dict) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET finished_at=?, status=?, counters=? WHERE id=?",
                (time.time(), status, json.dumps(counters), run_id),
            )


def _statements(script: str) -> list[str]:
    """A migration script as single statements (execute() takes one at a time; executescript
    would commit and end the transaction)."""
    out, buffer = [], ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                out.append(buffer.strip())
            buffer = ""
    if buffer.strip() and not all(ln.strip().startswith("--") or not ln.strip()
                                  for ln in buffer.splitlines()):
        out.append(buffer.strip())
    return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                  # alive, just not ours
    except (OSError, OverflowError, ValueError):
        return False
    return True


def _item(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["topics"] = json.loads(d["topics"])
    d["people"] = json.loads(d["people"])
    return d


def _card(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["sources"] = json.loads(d["sources"])
    d["params"] = json.loads(d["params"])
    return d
