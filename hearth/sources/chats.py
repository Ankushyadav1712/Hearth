"""Turn a chat's message stream into conversation windows (one Item each)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Iterable

from .base import Item

GAP_SECONDS = 6 * 3600
# A pause only starts a new window once the current one has some substance; otherwise a
# chat of short check-ins becomes dozens of "ok"-sized items. Never merge across more than this.
MIN_WINDOW_CHARS = 600
MAX_WINDOW_SPAN = 3 * 86400
MAX_MESSAGES = 80
MAX_CHARS = 6000
MAX_MESSAGE_CHARS = 1000


@dataclass
class Message:
    rowid: int
    ts: float
    sender: str
    text: str


@dataclass
class Chat:
    key: str                  # stable chat id (guid / jid)
    name: str                 # display name for titles and opt-in matching
    identifiers: tuple[str, ...]
    is_group: bool


def _parsed(cursor: str | None) -> dict:
    if not cursor:
        return {}
    try:
        data = json.loads(cursor)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _whole_numbers(data) -> dict[str, int]:
    if not isinstance(data, dict):
        return {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}


def load_cursor(cursor: str | None) -> dict[str, int]:
    """How far each chat has been read. A cursor written before there were two maps is that
    map on its own."""
    data = _parsed(cursor)
    return _whole_numbers(data.get("seen", data))


def load_since(cursor: str | None) -> dict[str, int]:
    """The date each chat is read from, settled the first time Hearth could have read it.

    The `days` window says where a chat starts; after that the floor stays where it is. It has
    to: the window moves on every night, and a chat whose turn comes later — because the run
    was full, or because it is far down a long backlog — would otherwise find its unread part
    now behind the window, gone with nothing to say it ever existed.
    """
    return _whole_numbers(_parsed(cursor).get("since", {}))


def dump_cursor(seen: dict[str, int], since: dict[str, int] | None = None) -> str:
    return json.dumps({"seen": seen, "since": since or {}}, sort_keys=True)


def wanted(chat: Chat, mode: str, include: Iterable[str], exclude: Iterable[str],
           one_way: bool) -> bool:
    """Is this conversation read this run?

    listed      only the ones the user named (the opt-in Hearth ships with).
    all         every conversation except the ones the user excluded and the one-way ones: a
                number that has only ever written to you and isn't in your Contacts, which is
                how a passcode, a bank alert or a delivery notice arrives. Reading those means
                keeping them, and they are worth nothing to remember.
    everything  those as well; only exclude_chats is left out.
    """
    if matches(chat, exclude):
        return False
    if mode == "listed":
        return matches(chat, include)
    if mode == "all" and one_way and not chat.is_group:
        return matches(chat, include)          # unless the user asked for this one by name
    return True


def matches(chat: Chat, include: Iterable[str]) -> bool:
    """Opt-in check: a chat is read only if the user listed its name or an identifier."""
    wanted = {w.strip().casefold() for w in include if w.strip()}
    names = {chat.name.casefold(), chat.key.casefold(), *(i.casefold() for i in chat.identifiers)}
    digits = {"".join(c for c in n if c.isdigit()) for n in names}
    for w in wanted:
        if w in names:
            return True
        wd = "".join(c for c in w if c.isdigit())
        if len(wd) >= 7 and any(d.endswith(wd[-10:]) for d in digits if d):
            return True
    return False


def windows(source: str, chat: Chat, messages: list[Message]) -> list[Item]:
    items: list[Item] = []
    current: list[Message] = []
    size = 0

    def flush():
        nonlocal current, size
        if current:
            items.append(_item(source, chat, current))
        current, size = [], 0

    for m in sorted(messages, key=lambda m: (m.ts, m.rowid)):
        text = " ".join(m.text.split())
        if not text:
            continue
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[:MAX_MESSAGE_CHARS] + "…"
        m = Message(m.rowid, m.ts, m.sender, text)
        line = len(m.sender) + len(text) + 4
        if current and (
            (m.ts - current[-1].ts > GAP_SECONDS and size >= MIN_WINDOW_CHARS)
            or m.ts - current[0].ts > MAX_WINDOW_SPAN
            or len(current) >= MAX_MESSAGES
            or size + line > MAX_CHARS
        ):
            flush()
        current.append(m)
        size += line
    flush()
    return items


def _item(source: str, chat: Chat, msgs: list[Message]) -> Item:
    day = time.strftime("%Y-%m-%d", time.localtime(msgs[0].ts))
    lines = [f"{m.sender}: {m.text}" for m in msgs]
    return Item(
        source=source,
        key=f"{chat.key}:{msgs[0].rowid}",
        kind="chat",
        title=f"{'Group chat' if chat.is_group else 'Chat'} with {chat.name} on {day}",
        text="\n".join(lines),
        ts=msgs[-1].ts,
        meta={
            "chat": chat.name,
            "group": chat.is_group,
            "messages": len(msgs),
            "first_rowid": msgs[0].rowid,
            "last_rowid": msgs[-1].rowid,
        },
    )
