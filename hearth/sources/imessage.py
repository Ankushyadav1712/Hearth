"""iMessage / SMS source (~/Library/Messages/chat.db). Per-chat opt-in only.

Since macOS Ventura most message bodies live only in `attributedBody`, an NSArchiver
"typedstream" blob. We extract the first NSString payload from it, which is the message text.
"""

from __future__ import annotations

import time
from pathlib import Path

from .. import config
from .base import Batch, Source, apple_time, probe, to_apple_time
from .chats import Chat, Message, dump_cursor, load_cursor, matches, windows
from .contacts import Contacts
from .sqlite_copy import open_copy

DB = "Library/Messages/chat.db"
GROUP_STYLE = 43
MAX_MESSAGES = 100_000


def decode_attributed_body(blob: bytes | None) -> str | None:
    """Pull the message text out of a typedstream attributedBody blob."""
    if not blob:
        return None
    idx = blob.find(b"NSString")
    if idx < 0:
        return None
    # After the class name: version/flags bytes, then '+' (0x2B) marks the string payload.
    plus = blob.find(b"+", idx + len(b"NSString"), idx + len(b"NSString") + 16)
    if plus < 0:
        return None
    pos = plus + 1
    if pos >= len(blob):
        return None
    length = blob[pos]
    pos += 1
    if length == 0x81:          # 2-byte little-endian length
        length = int.from_bytes(blob[pos:pos + 2], "little")
        pos += 2
    elif length == 0x82:        # 4-byte little-endian length
        length = int.from_bytes(blob[pos:pos + 4], "little")
        pos += 4
    raw = blob[pos:pos + length]
    if len(raw) != length:
        return None
    return raw.decode("utf-8", errors="replace")


class IMessageSource(Source):
    name = "imessage"

    def __init__(self, cfg: config.SourceConfig, path: Path | None = None,
                 contacts: Contacts | None = None):
        self.path = path or config.home_dir() / DB
        self.include = cfg.include_chats
        self.days = cfg.days
        self._contacts = contacts

    @property
    def contacts(self) -> Contacts:
        if self._contacts is None:
            self._contacts = Contacts.load()
        return self._contacts

    def status(self) -> str:
        return probe(self.path)

    def _chats(self, conn) -> dict[int, Chat]:
        members: dict[int, list[str]] = {}
        for r in conn.execute(
            "SELECT chj.chat_id, h.id FROM chat_handle_join chj JOIN handle h ON h.ROWID = chj.handle_id"
        ):
            members.setdefault(r["chat_id"], []).append(r["id"])
        chats = {}
        for r in conn.execute("SELECT ROWID, guid, chat_identifier, display_name, style FROM chat"):
            handles = members.get(r["ROWID"], [])
            is_group = r["style"] == GROUP_STYLE
            name = r["display_name"] or ""
            if not name:
                resolved = [self.contacts.name(h) or h for h in handles] or [r["chat_identifier"]]
                name = ", ".join(resolved) if is_group else resolved[0]
            chats[r["ROWID"]] = Chat(
                key=r["guid"],
                name=name,
                identifiers=tuple(filter(None, [r["chat_identifier"], *handles])),
                is_group=is_group,
            )
        return chats

    @staticmethod
    def _date_cutoff(conn, unix: float) -> float:
        """Messages stores `date` in seconds on old macOS and nanoseconds on new."""
        biggest = conn.execute("SELECT COALESCE(MAX(date), 0) FROM message").fetchone()[0]
        apple = to_apple_time(unix)
        return apple * 1e9 if biggest > 1e14 else apple

    def list_chats(self) -> list[tuple[Chat, int, bool]]:
        """(chat, recent message count, included?) for the opt-in picker."""
        with open_copy(self.path) as conn:
            chats = self._chats(conn)
            cutoff = self._date_cutoff(conn, time.time() - self.days * 86400)
            counts = dict(conn.execute(
                """SELECT cmj.chat_id, COUNT(*) FROM chat_message_join cmj
                   JOIN message m ON m.ROWID = cmj.message_id
                   WHERE m.date > ? GROUP BY cmj.chat_id""",
                (cutoff,),
            ).fetchall())
        rows = [(c, counts.get(cid, 0), matches(c, self.include)) for cid, c in chats.items()]
        return sorted(rows, key=lambda r: r[1], reverse=True)

    def read(self, cursor: str | None) -> Batch:
        """Cursor is a JSON map of chat guid → last ROWID read, so chats opted into later
        still get their recent history."""
        seen = load_cursor(cursor)
        if not self.include:
            return Batch([], cursor)
        unix_cutoff = time.time() - self.days * 86400
        items = []
        with open_copy(self.path) as conn:
            chats = self._chats(conn)
            cutoff = self._date_cutoff(conn, unix_cutoff)
            for cid, chat in chats.items():
                if not matches(chat, self.include):
                    continue
                rows = conn.execute(
                    f"""SELECT m.ROWID, m.text, m.attributedBody, m.date, m.is_from_me,
                               h.id AS handle
                        FROM message m
                        JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
                        LEFT JOIN handle h ON h.ROWID = m.handle_id
                        WHERE cmj.chat_id = ? AND m.ROWID > ? AND m.date > ?
                          AND COALESCE(m.associated_message_type, 0) = 0
                        ORDER BY m.ROWID DESC LIMIT {MAX_MESSAGES}""",
                    (cid, seen.get(chat.key, 0), cutoff),
                ).fetchall()
                if not rows:
                    continue
                seen[chat.key] = max(r["ROWID"] for r in rows)
                msgs = []
                for r in rows:
                    ts = apple_time(r["date"])
                    text = r["text"] or decode_attributed_body(r["attributedBody"]) or ""
                    if r["is_from_me"]:
                        sender = "Me"
                    else:
                        sender = self.contacts.name(r["handle"]) or r["handle"] or "Unknown"
                    msgs.append(Message(r["ROWID"], ts, sender, text))
                items.extend(windows(self.name, chat, msgs))
        return Batch(items, dump_cursor(seen))
