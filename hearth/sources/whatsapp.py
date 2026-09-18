"""WhatsApp desktop source (ChatStorage.sqlite). Per-chat opt-in only."""

from __future__ import annotations

import re
import time
from pathlib import Path

from .. import config
from .base import Batch, Source, apple_time, probe, to_apple_time
from .chats import Chat, Message, dump_cursor, load_cursor, matches, windows
from .contacts import Contacts
from .sqlite_copy import columns, has_table, open_copy

DB = "Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite"
# ZSESSIONTYPE values seen in real databases. Only real conversations are read: broadcast lists
# (2), Status stories (3) and Channels (5) are not chats with people.
DIRECT_SESSION = 0
GROUP_SESSIONS = {1, 4}          # 1 = group, 4 = community group
CHAT_SESSIONS = {DIRECT_SESSION, *GROUP_SESSIONS}

# ZMESSAGETYPE values that carry conversation text: 0 = text, 7 = text with a link. Others are
# media, system notices ("X added Y"), calls, deletions and so on.
TEXT_MESSAGE_TYPES = (0, 7)
MAX_MESSAGES = 100_000


def _jid_number(jid: str | None) -> str:
    return (jid or "").split("@", 1)[0]


def display_id(jid: str | None) -> str:
    """How to show someone we have no name for.

    Phone JIDs become "+<digits>" so the redactor recognises them as phone numbers (a bare digit
    run is deliberately not redacted, to spare order numbers and timestamps). "@lid" JIDs are
    WhatsApp's privacy IDs, not phone numbers, and carry no meaning for a reader.
    """
    jid = jid or ""
    number = _jid_number(jid)
    if jid.endswith("@lid") or not number.isdigit():
        return "WhatsApp user"
    return f"+{number}"


MENTION_RE = re.compile(r"@(\d{7,15})\b")


def resolve_mentions(text: str, names: dict[str, str]) -> str:
    """WhatsApp stores "@mentions" as the mentioned person's numeric ID. Show a name instead,
    or a neutral label, so no identifier reaches triage or the knowledge base."""
    def swap(m: re.Match) -> str:
        digits = m.group(1)
        name = names.get(digits)
        return f"@{name}" if name else "@WhatsApp user"
    return MENTION_RE.sub(swap, text)


class WhatsAppSource(Source):
    name = "whatsapp"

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
        chats = {}
        for r in conn.execute(
            "SELECT Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE FROM ZWACHATSESSION"
        ):
            if r["ZSESSIONTYPE"] not in CHAT_SESSIONS:
                continue
            jid = r["ZCONTACTJID"] or str(r["Z_PK"])
            number = _jid_number(jid)
            name = r["ZPARTNERNAME"] or self.contacts.name(number) or display_id(jid)
            chats[r["Z_PK"]] = Chat(
                key=jid,
                name=name,
                identifiers=(jid, number),
                is_group=r["ZSESSIONTYPE"] in GROUP_SESSIONS,
            )
        return chats

    def _push_names(self, conn) -> dict[str, str]:
        if not has_table(conn, "ZWAPROFILEPUSHNAME"):
            return {}
        return {r[0]: r[1] for r in conn.execute(
            "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZPUSHNAME IS NOT NULL")}

    def list_chats(self) -> list[tuple[Chat, int, bool]]:
        cutoff = to_apple_time(time.time() - self.days * 86400)
        with open_copy(self.path) as conn:
            chats = self._chats(conn)
            counts = dict(conn.execute(
                "SELECT ZCHATSESSION, COUNT(*) FROM ZWAMESSAGE WHERE ZMESSAGEDATE > ? "
                "GROUP BY ZCHATSESSION", (cutoff,)).fetchall())
        rows = [(c, counts.get(pk, 0), matches(c, self.include)) for pk, c in chats.items()]
        return sorted(rows, key=lambda r: r[1], reverse=True)

    def read(self, cursor: str | None) -> Batch:
        """Cursor is a JSON map of chat jid → last message Z_PK read."""
        seen = load_cursor(cursor)
        if not self.include:
            return Batch([], cursor)
        cutoff = to_apple_time(time.time() - self.days * 86400)
        items = []
        with open_copy(self.path) as conn:
            chats = self._chats(conn)
            push = self._push_names(conn)
            has_members = has_table(conn, "ZWAGROUPMEMBER")
            mention_names = {_jid_number(jid): name for jid, name in push.items()}
            if has_members:
                for jid, name in conn.execute(
                        "SELECT ZMEMBERJID, ZCONTACTNAME FROM ZWAGROUPMEMBER "
                        "WHERE ZCONTACTNAME IS NOT NULL"):
                    mention_names[_jid_number(jid)] = name
            member_join = (
                "LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER" if has_members else ""
            )
            member_cols = (
                "g.ZMEMBERJID AS member_jid, g.ZCONTACTNAME AS member_name" if has_members
                else "NULL AS member_jid, NULL AS member_name"
            )
            type_filter = (
                f"AND COALESCE(m.ZMESSAGETYPE, 0) IN {TEXT_MESSAGE_TYPES}"
                if "ZMESSAGETYPE" in columns(conn, "ZWAMESSAGE") else ""
            )
            for pk, chat in chats.items():
                if not matches(chat, self.include):
                    continue
                rows = conn.execute(
                    f"""SELECT m.Z_PK, m.ZISFROMME, m.ZTEXT, m.ZMESSAGEDATE, m.ZFROMJID,
                               {member_cols}
                        FROM ZWAMESSAGE m {member_join}
                        WHERE m.ZCHATSESSION = ? AND m.Z_PK > ? AND m.ZMESSAGEDATE > ?
                          {type_filter}
                        ORDER BY m.Z_PK DESC LIMIT {MAX_MESSAGES}""",
                    (pk, seen.get(chat.key, 0), cutoff),
                ).fetchall()
                if not rows:
                    continue
                seen[chat.key] = max(r["Z_PK"] for r in rows)
                msgs = []
                for r in rows:
                    if not r["ZTEXT"]:
                        continue
                    if r["ZISFROMME"]:
                        sender = "Me"
                    elif chat.is_group:
                        jid = r["member_jid"] or r["ZFROMJID"]
                        sender = (r["member_name"] or push.get(jid)
                                  or self.contacts.name(_jid_number(jid))
                                  or display_id(jid))
                    else:
                        sender = chat.name
                    msgs.append(Message(r["Z_PK"], apple_time(r["ZMESSAGEDATE"]), sender,
                                        resolve_mentions(r["ZTEXT"], mention_names)))
                items.extend(windows(self.name, chat, msgs))
        return Batch(items, dump_cursor(seen))
