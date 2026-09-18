"""Apple Mail source (~/Library/Mail/V*/MailData/Envelope Index).

One item per email received or sent in the last `days`, newest first, at most `max_items`.
The Envelope Index holds only headers and a short summary. The body comes from the message's
.emlx file (the whole message, or a .partial.emlx without its attachments) when it is on disk,
and from Mail's summary otherwise. Deleted, junk and draft messages, and anything in a Junk,
Trash or Drafts mailbox, are skipped.

One email can be stored more than once. Gmail keeps a single copy in All Mail and files it under
Inbox, Sent and so on with labels; other servers keep one copy per mailbox. Copies share a
Message-ID hash (messages.message_id, which Mail itself uses to spot duplicates), so they become
one item keyed by the lowest ROWID. If any copy or label is in a skipped mailbox, the email is.
"""

from __future__ import annotations

import email
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from email import policy
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .. import config
from .base import APPLE_EPOCH, Batch, Item, Source, SourceUnavailable, clip, probe
from .sqlite_copy import columns, open_copy

MAIL = "Library/Mail"
STORE = "MailData/Envelope Index"
DEFAULT_VERSION = "V10"          # the V-number grows with macOS releases; V10 since Ventura

# messages.flags uses the .emlx flag bits. Mail's own triggers confirm 1 = read, 2 = deleted.
FLAG_DELETED = 1 << 1
FLAG_DRAFT = 1 << 6
FLAG_JUNK = 1 << 24
SKIP_FLAGS = FLAG_DELETED | FLAG_DRAFT | FLAG_JUNK

# Mailboxes are matched on the last segment of their URL, case-insensitively, using the names
# iCloud, Gmail ("[Gmail]/Spam"), Exchange, Yahoo and plain IMAP servers give them.
# Junk and trash also cover everything filed below them ("Trash/Old", "INBOX.Junk.2024");
# drafts only count as the mailbox itself, so "Family/Drafts of the speech" is still read.
SKIP_ANYWHERE = frozenset({
    "junk", "junk e-mail", "junk email", "junk mail", "spam", "bulk", "bulk mail",
    "trash", "bin", "deleted", "deleted messages", "deleted items", "recycle bin",
})
SKIP_AS_MAILBOX = frozenset({"drafts", "draft"})
SKIP_MAILBOXES = SKIP_ANYWHERE | SKIP_AS_MAILBOX
# Outbox holds mail the user wrote that hasn't gone out yet: still the user's own words.
SENT_MAILBOXES = frozenset({"sent", "sent mail", "sent messages", "sent items", "outbox"})
ALL_MAIL = "all mail"            # Gmail's store of every message; a label names it better

REQUIRED = {
    "messages": {"subject", "sender", "mailbox", "date_received"},
    "subjects": {"subject"},
    "addresses": {"address"},
    "mailboxes": {"url"},
}
MAX_RECIPIENTS = 5
MAX_TITLE = 120
MAX_EMLX_BYTES = 5 * 1024 * 1024
MAX_HTML_CHARS = 1_000_000
FUTURE_SLACK = 86400             # tolerate a day of clock skew; anything later is misdated
CHUNK = 500                      # SQL variables per IN (...) query


def find_store(home: Path) -> Path:
    """The newest Mail database: the highest ~/Library/Mail/V<n> that has one."""
    root = home / MAIL
    found = []
    try:
        for entry in os.scandir(root):
            number = entry.name[1:]
            if (entry.name[:1] == "V" and number.isascii() and number.isdigit()
                    and os.path.exists(Path(entry.path) / STORE)):
                found.append((int(number), Path(entry.path)))
    except OSError:              # no Mail folder, or no Full Disk Access yet
        pass
    return (max(found)[1] if found else root / DEFAULT_VERSION) / STORE


def mailbox_name(url: str | None) -> str:
    """Last segment of a mailbox URL, decoded: ".../%5BGmail%5D/Sent%20Mail" → "Sent Mail"."""
    segments = [s for s in urlsplit(url or "").path.split("/") if s]
    name = unquote(segments[-1]).strip() if segments else ""
    if name[:6].casefold() == "inbox." and len(name) > 6:   # servers that nest with dots
        name = name[6:]
    return name


def mailbox_segments(url: str | None) -> list[str]:
    """Every decoded folder name on a mailbox's path, splitting dotted IMAP names too."""
    parts = []
    for segment in urlsplit(url or "").path.split("/"):
        name = unquote(segment).strip()
        if name:
            parts.extend(p.strip() for p in name.split(".") if p.strip())
    return parts


def skipped_mailbox(url: str | None) -> bool:
    parts = [p.casefold() for p in mailbox_segments(url)]
    name = mailbox_name(url).casefold()
    return (any(p in SKIP_ANYWHERE for p in parts) or name in SKIP_ANYWHERE
            or name in SKIP_AS_MAILBOX)


def person(name: str | None, address: str | None) -> str:
    name = (name or "").strip().strip('"').strip()
    address = (address or "").strip()
    if name and address and name.casefold() != address.casefold():
        return f"{name} <{address}>"
    return name or address


def received_sql(cols: set[str], apple_epoch: bool = False) -> str:
    """Unix seconds for when a message arrived.

    Mail stores Unix seconds. The epoch is decided once per database (see _uses_apple_epoch),
    never per row, so a genuinely old message (say from 1998) is not mistaken for a new one.
    """
    d = "COALESCE(m.date_received, m.date_sent)" if "date_sent" in cols else "m.date_received"
    return f"({d} + {APPLE_EPOCH})" if apple_epoch else d


def _uses_apple_epoch(conn, cols: set[str]) -> bool:
    """True only if no message date reaches 2001 in Unix time: then the whole database
    counts from 2001 (Apple's epoch). Any single Unix-looking date means Unix throughout."""
    d = "COALESCE(date_received, date_sent)" if "date_sent" in cols else "date_received"
    latest = conn.execute(f"SELECT MAX({d}) FROM messages").fetchone()[0]
    return latest is not None and latest < APPLE_EPOCH


# --- bodies ---------------------------------------------------------------------------------

_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")
_BLOCKS = frozenset({"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
                     "table", "blockquote"})
_HIDDEN = frozenset({"script", "style", "head", "title"})


class _TextOnly(HTMLParser):
    """HTML → text in one linear pass (a regex version could be made to take minutes by a
    single crafted email): drops scripts, styles and comments, breaks lines at blocks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN:
            self.hidden += 1
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_text(markup: str) -> str:
    """Crude HTML → text: drop scripts, styles and comments, break at blocks, strip tags."""
    parser = _TextOnly()
    try:
        parser.feed(markup[:MAX_HTML_CHARS])
        parser.close()
    except (AssertionError, ValueError):     # hopeless markup: keep what was parsed
        pass
    return "".join(parser.parts)


def tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = _INVISIBLE.sub("", text)
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _content(part) -> str:
    try:
        content = part.get_content()
    except LookupError:          # unknown charset: best effort
        content = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
    return content if isinstance(content, str) else ""


def message_text(raw: bytes) -> str | None:
    """Readable body of an RFC 822 message: its text/plain part, else its HTML de-tagged.
    Attachments are ignored. None when nothing readable is left."""
    try:
        msg = email.message_from_bytes(raw, policy=policy.default)
        for subtype in ("plain", "html"):
            part = msg.get_body(preferencelist=(subtype,))
            if part is None:
                continue
            text = _content(part)
            text = tidy(html_text(text) if subtype == "html" else text)
            if text:
                return text
    except Exception:  # malformed mail must never stop a run; the summary is used instead
        return None
    return None


def read_emlx(path: Path) -> str | None:
    """An .emlx file is a byte-count line, the RFC 822 message, then a plist of flags."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            size = int(f.readline(32))
            raw = f.read(max(0, min(size, MAX_EMLX_BYTES)))
    except (OSError, ValueError):
        return None
    return message_text(raw) if raw else None


def emlx_index(root: Path, wanted: set[int]) -> dict[int, Path]:
    """One pass over a Mail folder: message ROWID → its "<ROWID>.emlx" file, preferring a full
    copy over a ".partial.emlx". Symlinks are never followed; unreadable folders are skipped."""
    found: dict[int, Path] = {}
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    if e.name not in ("Attachments", "MailData"):
                        stack.append(Path(e.path))
                    continue
            except OSError:
                continue
            if not e.name.endswith(".emlx"):
                continue
            stem = e.name[:-len(".emlx")]
            partial = stem.endswith(".partial")
            if partial:
                stem = stem[:-len(".partial")]
            if not (stem.isascii() and stem.isdigit()):
                continue
            rowid = int(stem)
            if rowid in wanted and (not partial or rowid not in found):
                found[rowid] = Path(e.path)
    return found


# --- source ---------------------------------------------------------------------------------


@dataclass
class Envelope:
    """One email as Mail's database describes it, merged across its stored copies."""
    ids: list[int]                # ROWIDs of its copies, lowest (the item key) first
    received: float
    title: str
    sender: str
    summary: str
    mailboxes: list[str]          # every mailbox and label it is filed under
    to: list[str] = field(default_factory=list)

    @property
    def sent(self) -> bool:
        return any(n.casefold() in SENT_MAILBOXES for n in self.mailboxes)

    @property
    def mailbox(self) -> str:
        named = [n for n in self.mailboxes if n]
        return next((n for n in named if n.casefold() != ALL_MAIL), named[0] if named else "")


def _chunks(ids: list[int]):
    for i in range(0, len(ids), CHUNK):
        yield ids[i:i + CHUNK]


class MailSource(Source):
    name = "mail"

    def __init__(self, cfg: config.SourceConfig, path: Path | None = None,
                 now: float | None = None):
        self.path = path or find_store(config.home_dir())
        self.days = cfg.days
        self.max_items = max(0, cfg.max_items)
        self.now = now

    def status(self) -> str:
        return probe(self.path)

    def read(self, cursor: str | None) -> Batch:
        """No cursor: every run reads the window again, and the pipeline skips unchanged items."""
        now = self.now if self.now is not None else time.time()
        with open_copy(self.path) as conn:
            try:
                envelopes = self._envelopes(conn, now - self.days * 86400, now + FUTURE_SLACK)
                self._add_recipients(conn, envelopes)
            except sqlite3.DatabaseError as e:
                raise SourceUnavailable("unsupported Mail database", type(e).__name__) from e
        files = self._emlx_files(envelopes)
        items = []
        for env in envelopes:
            bodies = (read_emlx(files[i]) for i in env.ids if i in files)
            body = next((b for b in bodies if b), None) or tidy(env.summary)
            item = self._item(env, body)
            if item is not None:
                items.append(item)
        return Batch(items, None)

    def _envelopes(self, conn, since: float, until: float) -> list[Envelope]:
        for table, needed in REQUIRED.items():
            if not needed <= columns(conn, table):
                raise SourceUnavailable("unsupported Mail database", f"no usable {table} table")
        cols = columns(conn, "messages")
        received = received_sql(cols, _uses_apple_epoch(conn, cols))
        where = [f"{received} BETWEEN ? AND ?"]
        if "deleted" in cols:
            where.append("COALESCE(m.deleted, 0) = 0")
        if "flags" in cols:
            where.append(f"(COALESCE(m.flags, 0) & {SKIP_FLAGS}) = 0")
        where_sql = " AND ".join(where)
        args = (since, until)

        prefix = "m.subject_prefix" if "subject_prefix" in cols else "NULL"
        mid = "m.message_id" if "message_id" in cols else "0"
        name = "a.comment" if "comment" in columns(conn, "addresses") else "NULL"
        summary, summary_join = "NULL", ""
        if "summary" in cols and "summary" in columns(conn, "summaries"):
            summary, summary_join = "sm.summary", "LEFT JOIN summaries sm ON sm.ROWID = m.summary"
        rows = conn.execute(f"""
            SELECT m.ROWID AS id, {mid} AS mid, m.mailbox AS mailbox, {received} AS received,
                   {prefix} AS prefix, s.subject AS subject, a.address AS address,
                   {name} AS name, {summary} AS summary
            FROM messages m
            LEFT JOIN subjects s ON s.ROWID = m.subject
            LEFT JOIN addresses a ON a.ROWID = m.sender
            {summary_join}
            WHERE {where_sql}
        """, args).fetchall()
        if not rows:
            return []

        urls = {r[0]: r[1] for r in conn.execute("SELECT ROWID, url FROM mailboxes")}
        boxes = {k: mailbox_name(u) for k, u in urls.items()}
        labels: dict[int, list[int]] = {}
        if {"message_id", "mailbox_id"} <= columns(conn, "labels"):
            for r in conn.execute(
                    f"SELECT l.message_id, l.mailbox_id FROM labels l "
                    f"JOIN messages m ON m.ROWID = l.message_id WHERE {where_sql} "
                    f"ORDER BY l.mailbox_id", args):
                labels.setdefault(r[0], []).append(r[1])

        copies_of: dict[tuple, list] = {}
        for r in rows:
            copies_of.setdefault(("m", r["mid"]) if r["mid"] else ("r", r["id"]), []).append(r)
        envelopes = []
        for copies in copies_of.values():
            copies.sort(key=lambda r: r["id"])
            box_ids = [c["mailbox"] for c in copies]
            box_ids += [b for c in copies for b in labels.get(c["id"], ())]
            if any(skipped_mailbox(urls.get(b)) for b in box_ids):
                continue
            names = [boxes.get(b, "") for b in box_ids]
            first = copies[0]
            subject = (first["subject"] or "").strip()
            title = f"{(first['prefix'] or '').strip()} {subject}".strip() if subject else ""
            envelopes.append(Envelope(
                ids=[c["id"] for c in copies],
                received=float(first["received"]),
                title=title[:MAX_TITLE].rstrip(),
                sender=person(first["name"], first["address"]),
                summary=next((c["summary"] for c in copies if c["summary"]), ""),
                mailboxes=names,
            ))
        envelopes.sort(key=lambda e: (e.received, e.ids[0]), reverse=True)
        return envelopes[: self.max_items]

    def _add_recipients(self, conn, envelopes: list[Envelope]) -> None:
        """The To: line, in Mail's order (recipients.type 0 is To, 1 is Cc)."""
        cols = columns(conn, "recipients")
        if not envelopes or not {"message", "address"} <= cols:
            return
        name = "a.comment" if "comment" in columns(conn, "addresses") else "NULL"
        only_to = "AND COALESCE(r.type, 0) = 0" if "type" in cols else ""
        order = "r.position" if "position" in cols else "r.ROWID"
        by_id = {env.ids[0]: env for env in envelopes}
        for chunk in _chunks(list(by_id)):
            marks = ",".join("?" * len(chunk))
            for r in conn.execute(
                    f"SELECT r.message, a.address, {name} FROM recipients r "
                    f"JOIN addresses a ON a.ROWID = r.address "
                    f"WHERE r.message IN ({marks}) {only_to} ORDER BY r.message, {order}",
                    chunk):
                who = person(r[2], r[1])
                if who:
                    by_id[r[0]].to.append(who)

    def _emlx_files(self, envelopes: list[Envelope]) -> dict[int, Path]:
        # Bodies live beside the database, under the same V<n> folder: ROWIDs name them, and
        # ROWIDs only mean something to this database, so no other folder is ever searched.
        if not envelopes or self.path.parent.name != "MailData":
            return {}
        wanted = {i for env in envelopes for i in env.ids}
        return emlx_index(self.path.parent.parent, wanted)

    def _item(self, env: Envelope, body: str) -> Item | None:
        if not env.title and not body:
            return None
        lines = [f"From: {env.sender or 'unknown sender'}"]
        if env.to:
            more = len(env.to) - MAX_RECIPIENTS
            lines.append("To: " + ", ".join(env.to[:MAX_RECIPIENTS])
                         + (f" and {more} more" if more > 0 else ""))
        lines.append("Date: " + time.strftime("%a %Y-%m-%d %H:%M", time.localtime(env.received)))
        text = "\n".join(lines) + (f"\n\n{body}" if body else "")
        return Item(
            source=self.name,
            key=str(env.ids[0]),
            kind="email",
            title=env.title or "(no subject)",
            text=clip(text),
            ts=env.received,
            meta={"sent": env.sent, "mailbox": env.mailbox},
        )
