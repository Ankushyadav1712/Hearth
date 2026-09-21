"""WhatsApp desktop source (ChatStorage.sqlite). Which chats are read is the
`[sources.whatsapp] chats` mode: the listed ones, or all of them bar the one-way senders."""

from __future__ import annotations

import re
import time
from pathlib import Path

from .. import config
from .base import Batch, Source, apple_time, probe, to_apple_time
from .chats import Chat, Message, dump_cursor, load_cursor, load_since, wanted, windows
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
# Messages read from one chat in one run: a long history arrives over a few runs rather than
# in one that never ends.
MESSAGES_PER_RUN = 400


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
        self.mode = cfg.chats
        self.include = cfg.include_chats
        self.exclude = cfg.exclude_chats
        self.days = cfg.days
        self.limit = max(0, cfg.max_items)      # items per run: a backlog is read over several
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
        """Every chat, how many messages it has in the window, and whether this run would read
        it — under the mode in force, not just the opt-in list."""
        cutoff = to_apple_time(time.time() - self.days * 86400)
        with open_copy(self.path) as conn:
            chats = self._chats(conn)
            counts = dict(conn.execute(
                "SELECT ZCHATSESSION, COUNT(*) FROM ZWAMESSAGE WHERE ZMESSAGEDATE > ? "
                "GROUP BY ZCHATSESSION", (cutoff,)).fetchall())
            one_way = self._one_way(conn)
        rows = [(c, counts.get(pk, 0),
                 wanted(c, self.mode, self.include, self.exclude, pk in one_way))
                for pk, c in chats.items()]
        return sorted(rows, key=lambda r: r[1], reverse=True)

    def _one_way(self, conn) -> set[int]:
        """Chats nothing has ever been sent to from here, whose number isn't in Contacts: the
        shape a passcode, a bank alert or a delivery notice arrives in.

        Ever, not "within the window": whether someone is a stranger can't depend on today's
        date, or a chat you answered last year would quietly become one and stop being read.
        """
        answered = {row[0] for row in conn.execute(
            "SELECT DISTINCT ZCHATSESSION FROM ZWAMESSAGE WHERE ZISFROMME = 1")}
        # Linked to a card in Contacts. Not in every version of the database, so it is asked
        # for only where it exists; the Contacts lookup below stands on its own.
        # Real databases store 0, not NULL, for "no card in Contacts" — on the Mac this was
        # written for, every one of 512 sessions holds 0 — so IS NOT NULL would mean everyone.
        known = {row[0] for row in conn.execute(
            "SELECT Z_PK FROM ZWACHATSESSION WHERE ZCONTACTABID > 0")} \
            if "ZCONTACTABID" in columns(conn, "ZWACHATSESSION") else set()
        one_way = set()
        for pk, chat in self._chats(conn).items():
            if pk in answered or pk in known or chat.is_group:
                continue
            if any(self.contacts.name(_jid_number(i)) for i in (chat.key, *chat.identifiers)):
                continue
            one_way.add(pk)
        return one_way

    def read(self, cursor: str | None) -> Batch:
        """Cursor is a JSON map of chat jid → last message Z_PK read."""
        seen = load_cursor(cursor)
        since = load_since(cursor)
        if self.mode == "listed" and not self.include:
            return Batch([], cursor)
        cutoff = to_apple_time(time.time() - self.days * 86400)
        items = []
        waiting = 0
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
            one_way = self._one_way(conn)
            # The newest message in each chat, so "still to catch up" counts the chats that
            # really have something unread rather than every chat this run did not reach.
            newest = {pk: last or 0 for pk, last in conn.execute(
                "SELECT ZCHATSESSION, MAX(Z_PK) FROM ZWAMESSAGE WHERE ZMESSAGEDATE > ? "
                "GROUP BY ZCHATSESSION", (cutoff,))}
            recent = ({pk: date or 0.0 for pk, date in conn.execute(
                "SELECT Z_PK, ZLASTMESSAGEDATE FROM ZWACHATSESSION")}
                if "ZLASTMESSAGEDATE" in columns(conn, "ZWACHATSESSION") else {})
            # Busiest first, so a backlog is read in the order it is likely to matter. A chat
            # already read comes back empty next run, which lets the next ones have their turn.
            for pk, chat in sorted(chats.items(),
                                   key=lambda kv: -recent.get(kv[0], 0.0)):
                if not wanted(chat, self.mode, self.include, self.exclude, pk in one_way):
                    continue
                # Where this chat is read from, settled now even if its turn is later: the
                # window moves on nightly and would take the unread part with it. It only ever
                # moves back, so widening `days` still brings in more.
                floor = min(since.get(chat.key, int(cutoff)), int(cutoff))
                since[chat.key] = floor
                if len(items) >= self.limit:
                    if newest.get(pk, 0) > seen.get(chat.key, 0):
                        waiting += 1          # its turn next run: its cursor is left alone
                    continue
                rows = conn.execute(
                    f"""SELECT m.Z_PK, m.ZISFROMME, m.ZTEXT, m.ZMESSAGEDATE, m.ZFROMJID,
                               {member_cols}
                        FROM ZWAMESSAGE m {member_join}
                        WHERE m.ZCHATSESSION = ? AND m.Z_PK > ? AND m.ZMESSAGEDATE > ?
                          {type_filter}
                        ORDER BY m.Z_PK ASC LIMIT {MESSAGES_PER_RUN}""",
                    (pk, seen.get(chat.key, 0), floor),
                ).fetchall()
                if len(rows) == MESSAGES_PER_RUN:
                    waiting += 1              # there may be more of this one: read next run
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
        notes = [f"{waiting} chat(s) still to catch up: the next run reads more"] if waiting else []
        return Batch(items, dump_cursor(seen, since), notes=notes)
