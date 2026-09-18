"""Mail source tests. Every database and .emlx file here is synthetic; columns mirror the real
Envelope Index (macOS Mail V10)."""

import os
import sqlite3
import time
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import pytest

from hearth import config, triage
from hearth.sources import NOT_FOUND, AVAILABLE, SourceUnavailable
from hearth.sources import mail
from hearth.sources.base import APPLE_EPOCH

NOW = 1_790_000_000.0            # fixed "now" (2026-09-21)
HOUR = 3600
DAY = 86400
ACCOUNT = "imap://0A1B2C3D-4E5F-ACCOUNT"
PLIST = b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict/></plist>\n'

SCHEMA = """
    CREATE TABLE messages (ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER NOT NULL DEFAULT 0, global_message_id INTEGER NOT NULL DEFAULT 0,
        remote_id INTEGER, document_id TEXT, sender INTEGER, subject_prefix TEXT,
        subject INTEGER NOT NULL, summary INTEGER, date_sent INTEGER, date_received INTEGER,
        mailbox INTEGER NOT NULL, flags INTEGER NOT NULL DEFAULT 0,
        read INTEGER NOT NULL DEFAULT 0, flagged INTEGER NOT NULL DEFAULT 0,
        deleted INTEGER NOT NULL DEFAULT 0, size INTEGER NOT NULL DEFAULT 0,
        conversation_id INTEGER NOT NULL DEFAULT 0, display_date INTEGER,
        automated_conversation INTEGER DEFAULT 0, is_urgent INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL);
    CREATE TABLE summaries (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, summary TEXT NOT NULL);
    CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT NOT NULL,
        comment TEXT NOT NULL);
    CREATE TABLE recipients (ROWID INTEGER PRIMARY KEY, message INTEGER NOT NULL,
        address INTEGER NOT NULL, type INTEGER, position INTEGER);
    CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL,
        total_count INTEGER NOT NULL DEFAULT 0, source INTEGER);
    CREATE TABLE labels (message_id INTEGER, mailbox_id INTEGER,
        PRIMARY KEY(message_id, mailbox_id)) WITHOUT ROWID;
    CREATE TABLE message_global_data (ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER, generated_summary INTEGER);
"""

BOXES = {1: "INBOX", 2: "Sent Messages", 3: "Junk", 4: "Deleted Messages", 5: "Drafts",
         6: "Archive"}
SAM = ("sam@example.com", "Sam Lee")


def db_path(home: Path, version: str = "V10") -> Path:
    return home / "Library" / "Mail" / version / "MailData" / "Envelope Index"


def box_url(name: str) -> str:
    if "://" in name:
        return name
    return f"{ACCOUNT}/" + "/".join(quote(part) for part in name.split("/"))


def make_mail(home: Path, messages: list[dict], boxes: dict[int, str] = BOXES,
              labels: list[tuple[int, int]] = (), apple: bool = False,
              version: str = "V10", path: Path | None = None) -> Path:
    """messages: {id, ts?, subject?, prefix?, from?, to?, cc?, summary?, box?, mid?, flags?,
    deleted?, received? (raw value, overrides ts)}"""
    db = path or db_path(home, version)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    for rowid, name in boxes.items():
        conn.execute("INSERT INTO mailboxes (ROWID, url) VALUES (?, ?)", (rowid, box_url(name)))

    def address(a):
        a = (a, "") if isinstance(a, str) else a
        row = conn.execute("SELECT ROWID FROM addresses WHERE address = ? AND comment = ?",
                           a).fetchone()
        return row[0] if row else conn.execute(
            "INSERT INTO addresses (address, comment) VALUES (?, ?)", a).lastrowid

    def text_row(table, column, value):
        row = conn.execute(f"SELECT ROWID FROM {table} WHERE {column} = ?", (value,)).fetchone()
        return row[0] if row else conn.execute(
            f"INSERT INTO {table} ({column}) VALUES (?)", (value,)).lastrowid

    for m in messages:
        ts = m.get("ts", NOW - DAY)
        date = int(ts - APPLE_EPOCH if apple else ts)
        received = m["received"] if "received" in m else date
        conn.execute(
            "INSERT INTO messages (ROWID, message_id, global_message_id, sender, subject_prefix,"
            " subject, summary, date_sent, date_received, mailbox, flags, deleted)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (m["id"], m.get("mid", 0), m.get("mid", 0) or m["id"], address(m.get("from", SAM)),
             m.get("prefix"), text_row("subjects", "subject", m.get("subject", "Hello")),
             text_row("summaries", "summary", m["summary"]) if m.get("summary") else None,
             date - 60, received, m.get("box", 1), m.get("flags", 0), m.get("deleted", 0)),
        )
        for kind, key in ((0, "to"), (1, "cc")):
            for pos, a in enumerate(m.get(key, [])):
                conn.execute("INSERT INTO recipients (message, address, type, position) "
                             "VALUES (?,?,?,?)", (m["id"], address(a), kind, pos))
    for message_id, mailbox_id in labels:
        conn.execute("INSERT INTO labels VALUES (?, ?)", (message_id, mailbox_id))
    conn.commit()
    conn.close()
    return db


def rfc822(body: str = "", subject: str = "Hello", html: str | None = None) -> EmailMessage:
    m = EmailMessage()
    m["From"] = "Sam Lee <sam@example.com>"
    m["To"] = "me@example.com"
    m["Subject"] = subject
    if body:
        m.set_content(body)
    if html is not None:
        if body:
            m.add_alternative(html, subtype="html")
        else:
            m.set_content(html, subtype="html")
    return m


def write_emlx(home: Path, rowid: int, message, partial: bool = False,
               version: str = "V10", mailbox: str = "INBOX.mbox") -> Path:
    folder = (home / "Library" / "Mail" / version / "0A1B2C3D-ACCOUNT" / mailbox
              / "9F8E7D6C-STORE" / "Data" / "3" / "Messages")
    folder.mkdir(parents=True, exist_ok=True)
    raw = message if isinstance(message, bytes) else message.as_bytes()
    path = folder / f"{rowid}{'.partial' if partial else ''}.emlx"
    path.write_bytes(f"{len(raw)}\n".encode() + raw + PLIST)
    return path


def source(**kw) -> mail.MailSource:
    cfg = config.SourceConfig(days=kw.pop("days", 30), max_items=kw.pop("max_items", 300))
    return mail.MailSource(cfg, now=kw.pop("now", NOW), **kw)


def read(**kw):
    return source(**kw).read(None).items


def when(ts: float) -> str:
    return time.strftime("%a %Y-%m-%d %H:%M", time.localtime(ts))


# --- the item -------------------------------------------------------------------------------

def test_reads_an_email_with_its_body(hearth_home):
    make_mail(hearth_home, [{
        "id": 7, "ts": NOW - 2 * HOUR, "prefix": "Re:", "subject": "Lunch on Friday",
        "from": SAM, "to": [("me@example.com", "Me Myself"), "alex@example.com"],
        "cc": [("boss@example.com", "Boss")], "summary": "preview only",
    }])
    write_emlx(hearth_home, 7, rfc822("Can we move lunch to 1pm?\r\n\r\n\r\n\r\nThanks"))

    batch = source().read(None)
    assert batch.cursor is None
    [item] = batch.items
    assert (item.source, item.key, item.kind) == ("mail", "7", "email")
    assert item.title == "Re: Lunch on Friday"
    assert item.text == (
        "From: Sam Lee <sam@example.com>\n"
        "To: Me Myself <me@example.com>, alex@example.com\n"
        f"Date: {when(NOW - 2 * HOUR)}\n"
        "\n"
        "Can we move lunch to 1pm?\n\nThanks"
    )
    assert "boss@example.com" not in item.text           # Cc is not listed
    assert item.ts == NOW - 2 * HOUR
    assert item.meta == {"sent": False, "mailbox": "INBOX"}
    assert "received by the user" in triage.describe(item)


def test_newest_first_and_capped(hearth_home):
    make_mail(hearth_home, [{"id": i, "ts": NOW - i * HOUR, "summary": f"body {i}"}
                            for i in range(1, 6)])
    assert [i.key for i in read(max_items=3)] == ["1", "2", "3"]
    assert [i.key for i in read()] == ["1", "2", "3", "4", "5"]
    assert read(max_items=0) == []


def test_window_boundaries(hearth_home):
    make_mail(hearth_home, [
        {"id": 1, "ts": NOW - 30 * DAY, "summary": "exactly at the edge"},
        {"id": 2, "ts": NOW - 30 * DAY - 1, "summary": "a second too old"},
        {"id": 3, "ts": NOW + HOUR, "summary": "clock skew"},
        {"id": 4, "ts": NOW + 2 * DAY, "summary": "misdated future"},
        {"id": 5, "ts": NOW - 5 * DAY, "summary": "recent"},
    ])
    assert [i.key for i in read()] == ["3", "5", "1"]
    assert [i.key for i in read(days=1)] == ["3"]


@pytest.mark.parametrize("apple", [False, True])
def test_unix_and_apple_epoch_dates_read_the_same(hearth_home, apple):
    make_mail(hearth_home, [
        {"id": 1, "ts": NOW - 3 * HOUR, "summary": "one"},
        {"id": 2, "ts": NOW - 40 * DAY, "summary": "too old"},
        {"id": 3, "ts": NOW - HOUR, "summary": "two"},
    ], apple=apple)
    items = read()
    assert [i.key for i in items] == ["3", "1"]
    assert [i.ts for i in items] == [NOW - HOUR, NOW - 3 * HOUR]


def test_apple_epoch_database_is_read_as_apple_time(hearth_home):
    """A database whose dates all count from 2001 is read that way, as a whole."""
    make_mail(hearth_home, [
        {"id": 2, "received": int(NOW - HOUR - APPLE_EPOCH), "summary": "apple"},
        {"id": 3, "received": int(NOW - 3 * HOUR - APPLE_EPOCH), "summary": "apple, older"},
    ])
    items = read()
    assert [i.key for i in items] == ["2", "3"] and items[0].ts == NOW - HOUR


def test_epoch_is_decided_per_database_not_per_row(hearth_home):
    """Review: a genuine 1998 Unix date used to be misread as Apple time (2029) or as new
    mail. One Unix-looking date means the whole database is Unix."""
    make_mail(hearth_home, [
        {"id": 1, "received": int(NOW - 2 * HOUR), "summary": "unix"},
        {"id": 4, "received": 900_000_000, "summary": "1998"},
    ])
    assert [i.key for i in read(days=36500)] == ["1", "4"]
    assert [i.key for i in read()] == ["1"]


def test_missing_received_date_falls_back_to_sent_date(hearth_home):
    make_mail(hearth_home, [{"id": 1, "ts": NOW - HOUR, "received": None, "summary": "x"}])
    [item] = read()
    assert item.ts == NOW - HOUR - 60


def test_deleted_draft_and_junk_messages_are_skipped(hearth_home):
    make_mail(hearth_home, [
        {"id": 1, "deleted": 1, "summary": "removed"},
        {"id": 2, "flags": mail.FLAG_DELETED, "summary": "marked deleted"},
        {"id": 3, "flags": mail.FLAG_DRAFT | 1, "summary": "a draft"},
        {"id": 4, "flags": mail.FLAG_JUNK, "summary": "junk"},
        {"id": 5, "flags": 1 | 1 << 4, "summary": "read and flagged: kept"},
        {"id": 6, "flags": 1 << 25, "summary": "marked not junk: kept"},
    ])
    assert sorted(i.key for i in read()) == ["5", "6"]


# --- mailboxes ------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "Junk", "Spam", "[Gmail]/Spam", "Junk E-mail", "Junk Email", "Bulk Mail", "JUNK",
    "Trash", "[Gmail]/Trash", "[Gmail]/Bin", "Deleted Messages", "Deleted Items", "trash",
    "Drafts", "[Gmail]/Drafts", "INBOX.Trash", "INBOX/Junk", "Projects/Old/Trash",
])
def test_junk_trash_and_draft_mailboxes_are_skipped(hearth_home, name):
    make_mail(hearth_home, [{"id": 1, "box": 1, "summary": "hidden"}], boxes={1: name})
    assert read() == []


@pytest.mark.parametrize("name, shown", [
    ("Sent Messages", "Sent Messages"),
    ("[Gmail]/Sent Mail", "Sent Mail"),
    ("Sent Items", "Sent Items"),
    ("sent", "sent"),
    ("INBOX.Sent", "Sent"),
    ("Outbox", "Outbox"),
])
def test_sent_mailboxes_mark_the_email_as_sent(hearth_home, name, shown):
    make_mail(hearth_home, [{"id": 1, "box": 1, "summary": "I wrote this"}], boxes={1: name})
    [item] = read()
    assert item.meta == {"sent": True, "mailbox": shown}
    assert "sent by the user" in triage.describe(item)


@pytest.mark.parametrize("name", ["Archive", "Receipts", "Trashy Novels", "Sentinel",
                                  "Family/Drafts of wedding speech", "Café ☕"])
def test_ordinary_folders_are_read(hearth_home, name):
    make_mail(hearth_home, [{"id": 1, "box": 1, "summary": "keep me"}], boxes={1: name})
    [item] = read()
    assert item.meta == {"sent": False, "mailbox": name.rsplit("/", 1)[-1]}


@pytest.mark.parametrize("url, name", [
    ("imap://acct/%5BGmail%5D/Sent%20Mail", "Sent Mail"),
    ("local://local/Caf%C3%A9", "Café"),
    ("ews://acct/Inbox/", "Inbox"),
    ("imap://acct/INBOX", "INBOX"),
    ("imap://acct/INBOX.Receipts", "Receipts"),
    ("imap://acct/Half%2FHalf", "Half/Half"),
    ("imap://acct", ""),
    ("", ""),
    (None, ""),
])
def test_mailbox_name(url, name):
    assert mail.mailbox_name(url) == name


def test_gmail_labels_decide_the_mailbox(hearth_home):
    boxes = {1: "[Gmail]/All Mail", 2: "INBOX", 3: "[Gmail]/Sent Mail", 4: "[Gmail]/Drafts",
             5: "[Gmail]/Spam", 6: "Receipts"}
    make_mail(hearth_home, [
        {"id": 10, "ts": NOW - 1 * HOUR, "box": 1, "summary": "in the inbox"},
        {"id": 11, "ts": NOW - 2 * HOUR, "box": 1, "summary": "sent by me"},
        {"id": 12, "ts": NOW - 3 * HOUR, "box": 1, "summary": "a draft"},
        {"id": 13, "ts": NOW - 4 * HOUR, "box": 1, "summary": "archived"},
        {"id": 14, "ts": NOW - 5 * HOUR, "box": 1, "summary": "spam"},
        {"id": 15, "ts": NOW - 6 * HOUR, "box": 1, "summary": "two labels"},
    ], boxes=boxes, labels=[(10, 2), (11, 3), (12, 4), (14, 2), (14, 5), (15, 6), (15, 2)])
    items = {i.key: i.meta for i in read()}
    assert items == {
        "10": {"sent": False, "mailbox": "INBOX"},
        "11": {"sent": True, "mailbox": "Sent Mail"},
        "13": {"sent": False, "mailbox": "All Mail"},
        "15": {"sent": False, "mailbox": "INBOX"},
    }


def test_copies_of_one_email_become_one_item(hearth_home):
    make_mail(hearth_home, [
        {"id": 20, "mid": 555, "box": 6, "ts": NOW - HOUR, "summary": "copy a"},
        {"id": 21, "mid": 555, "box": 1, "ts": NOW - HOUR, "summary": "copy b"},
        # no Message-ID hash: never merged
        {"id": 30, "mid": 0, "ts": NOW - 2 * HOUR, "summary": "first"},
        {"id": 31, "mid": 0, "ts": NOW - 2 * HOUR, "summary": "second"},
        # sent to myself: one item, marked sent
        {"id": 40, "mid": 777, "box": 1, "ts": NOW - 3 * HOUR, "summary": "note to self"},
        {"id": 41, "mid": 777, "box": 2, "ts": NOW - 3 * HOUR, "summary": "note to self"},
        # one copy binned: the whole email is skipped
        {"id": 50, "mid": 888, "box": 1, "ts": NOW - 4 * HOUR, "summary": "binned"},
        {"id": 51, "mid": 888, "box": 4, "ts": NOW - 4 * HOUR, "summary": "binned"},
        # a deleted copy doesn't count
        {"id": 60, "mid": 999, "box": 4, "deleted": 1, "ts": NOW - 5 * HOUR, "summary": "x"},
        {"id": 61, "mid": 999, "box": 6, "ts": NOW - 5 * HOUR, "summary": "restored"},
    ])
    items = {i.key: i for i in read()}
    assert sorted(items) == ["20", "30", "31", "40", "61"]
    assert items["20"].meta == {"sent": False, "mailbox": "Archive"}
    assert items["20"].text.endswith("copy a")
    assert items["40"].meta["sent"] is True
    assert items["61"].meta == {"sent": False, "mailbox": "Archive"}


def test_body_comes_from_any_copy(hearth_home):
    make_mail(hearth_home, [
        {"id": 50, "mid": 5, "box": 1, "summary": "preview"},
        {"id": 51, "mid": 5, "box": 6, "summary": "preview"},
    ])
    write_emlx(hearth_home, 51, rfc822("The full text lives in the archived copy."),
               mailbox="Archive.mbox")
    [item] = read()
    assert item.key == "50"
    assert item.text.endswith("The full text lives in the archived copy.")


# --- bodies ---------------------------------------------------------------------------------

def test_summary_is_used_without_an_emlx(hearth_home):
    make_mail(hearth_home, [{"id": 1, "summary": "  Short   preview of the mail  "}])
    [item] = read()
    assert item.text.endswith("\n\nShort preview of the mail")


def test_headers_only_when_there_is_no_body(hearth_home):
    make_mail(hearth_home, [{"id": 1, "ts": NOW - HOUR, "subject": "Call me"}])
    [item] = read()
    assert item.text == f"From: Sam Lee <sam@example.com>\nDate: {when(NOW - HOUR)}"


def test_full_emlx_wins_over_partial(hearth_home):
    make_mail(hearth_home, [{"id": 3, "summary": "preview"}, {"id": 4, "summary": "preview"}])
    write_emlx(hearth_home, 3, rfc822("partial body"), partial=True)
    write_emlx(hearth_home, 3, rfc822("full body"), mailbox="Other.mbox")
    write_emlx(hearth_home, 4, rfc822("only a partial"), partial=True)
    bodies = {i.key: i.text.rsplit("\n", 1)[-1] for i in read()}
    assert bodies == {"3": "full body", "4": "only a partial"}


def test_unreadable_emlx_falls_back_to_summary(hearth_home):
    make_mail(hearth_home, [{"id": i, "summary": f"summary {i}"} for i in range(1, 5)])
    folder = write_emlx(hearth_home, 1, rfc822("ok")).parent
    (folder / "1.emlx").write_bytes(b"not a number\nFrom: x\n\nbody")
    (folder / "2.emlx").write_bytes(b"")
    (folder / "3.emlx").write_bytes(b"0\n")
    (folder / "4.emlx").write_bytes(b"9999\nSubject: short file\n\nThe rest is missing")
    bodies = {i.key: i.text.rsplit("\n", 1)[-1] for i in read()}
    assert bodies == {"1": "summary 1", "2": "summary 2", "3": "summary 3",
                      "4": "The rest is missing"}


def test_symlinks_are_never_followed(hearth_home, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    secret = outside / "secret.emlx"
    secret.write_bytes(b"20\nSubject: x\n\nsecret text\n")
    (outside / "Messages").mkdir()
    (outside / "Messages" / "2.emlx").write_bytes(b"20\nSubject: x\n\nsecret text\n")
    make_mail(hearth_home, [{"id": 1, "summary": "summary 1"},
                            {"id": 2, "summary": "summary 2"}])
    folder = write_emlx(hearth_home, 99, rfc822("unrelated")).parent
    (folder / "1.emlx").symlink_to(secret)
    (folder.parent / "linked").symlink_to(outside, target_is_directory=True)
    texts = " ".join(i.text for i in read())
    assert "secret" not in texts and "summary 1" in texts and "summary 2" in texts


def test_only_the_databases_own_folder_is_searched(hearth_home):
    make_mail(hearth_home, [{"id": 1, "summary": "summary"}])
    make_mail(hearth_home, [], version="V9")
    write_emlx(hearth_home, 1, rfc822("an older Mail version's message 1"), version="V9")
    write_emlx(hearth_home, 1, rfc822("in attachments"), mailbox="INBOX.mbox/Attachments")
    [item] = read()
    assert item.text.endswith("summary")


def test_a_database_outside_maildata_reads_no_emlx(hearth_home):
    db = make_mail(hearth_home, [{"id": 1, "summary": "summary"}],
                   path=hearth_home / "elsewhere" / "Envelope Index")
    stray = hearth_home / "elsewhere" / "1.emlx"
    raw = rfc822("stray").as_bytes()
    stray.write_bytes(f"{len(raw)}\n".encode() + raw)
    [item] = read(path=db)
    assert item.text.endswith("summary")


def test_body_is_clipped(hearth_home):
    make_mail(hearth_home, [{"id": 1}])
    write_emlx(hearth_home, 1, rfc822("word " * 5000))
    [item] = read()
    assert len(item.text) < 8100 and item.text.endswith("[…truncated]")


def test_plain_text_is_preferred():
    m = rfc822("Plain version", html="<p>HTML version</p>")
    assert mail.message_text(m.as_bytes()) == "Plain version"


def test_html_is_detagged():
    markup = (
        "<html><head><title>Ignore</title><style>p { color: red; }</style></head><body>"
        "<script>var x = 1;</script><!-- tracking -->"
        "<h1>Order&nbsp;shipped</h1><p>Hi Sam,<br>your parcel &amp; receipt</p>"
        "<div>Arrives <b>Friday</b></div>" + chr(0x200C) + chr(0x034F) + "</body></html>"
    )
    text = mail.message_text(rfc822(html=markup).as_bytes())
    assert text == "Order shipped\n\nHi Sam,\nyour parcel & receipt\n\nArrives Friday"


def test_empty_plain_part_falls_back_to_html():
    m = rfc822("   \n", html="<p>The real content</p>")
    assert mail.message_text(m.as_bytes()) == "The real content"


def test_attachments_are_ignored():
    m = rfc822("See the attached list.")
    m.add_attachment("SECRET ATTACHMENT TEXT", filename="list.txt")
    m.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="a.pdf")
    assert mail.message_text(m.as_bytes()) == "See the attached list."
    only = EmailMessage()
    only.add_attachment("SECRET ATTACHMENT TEXT", filename="list.txt")
    assert mail.message_text(only.as_bytes()) is None


def test_charsets_and_unicode():
    latin = (b"Subject: x\nContent-Type: text/plain; charset=iso-8859-1\n"
             b"Content-Transfer-Encoding: 8bit\n\ncaf\xe9 cr\xe8me")
    assert mail.message_text(latin) == "café crème"
    unknown = (b"Subject: x\nContent-Type: text/plain; charset=x-made-up\n"
               b"Content-Transfer-Encoding: 8bit\n\nstill readable \xc3\xa9")
    assert mail.message_text(unknown) == "still readable é"
    assert mail.message_text(rfc822("日本語のメール 🎉").as_bytes()) == "日本語のメール 🎉"


@pytest.mark.parametrize("raw", [
    b"",
    b"\x00\x01\x02\xff" * 50,
    b"Content-Type: multipart/mixed; boundary=zzz\n\n--zzz\nContent-Type: text/plain\n\n",
    b"Content-Type: application/pkcs7-mime; smime-type=enveloped-data\n\nMIAGCSqGSIb3DQEHA6CA",
    b"Content-Type: text/plain\nContent-Transfer-Encoding: base64\n\n!!!not base64!!!",
])
def test_malformed_messages_never_raise(raw):
    result = mail.message_text(raw)
    assert result is None or isinstance(result, str)


def test_unicode_subject_and_names(hearth_home):
    make_mail(hearth_home, [{"id": 1, "subject": "Ünïcödé 🎉 plans", "prefix": "Fwd:",
                             "from": ("zoe@example.com", '"Zoë Ångström"'),
                             "to": [("ren@example.jp", "山田 蓮")]}])
    write_emlx(hearth_home, 1, rfc822("日本語のメール"))
    [item] = read()
    assert item.title == "Fwd: Ünïcödé 🎉 plans"
    assert item.text.startswith("From: Zoë Ångström <zoe@example.com>\nTo: 山田 蓮 <ren@example.jp>")
    assert item.text.endswith("日本語のメール")


def test_subjectless_mail(hearth_home):
    make_mail(hearth_home, [
        {"id": 1, "subject": "", "summary": "body without a subject"},
        {"id": 2, "subject": "   ", "prefix": "Re:"},
        {"id": 3, "subject": "x" * 300},
    ])
    items = {i.key: i for i in read()}
    assert sorted(items) == ["1", "3"]
    assert items["1"].title == "(no subject)"
    assert len(items["3"].title) == mail.MAX_TITLE


def test_to_line_lists_the_first_few(hearth_home):
    make_mail(hearth_home, [{"id": 1, "summary": "x",
                             "to": [f"p{i}@example.com" for i in range(8)]}])
    [item] = read()
    assert item.text.split("\n")[1] == (
        "To: p0@example.com, p1@example.com, p2@example.com, p3@example.com, p4@example.com "
        "and 3 more")


def test_recipients_follow_position(hearth_home):
    db = make_mail(hearth_home, [{"id": 1, "summary": "x", "to": ["a@x.com", "b@x.com"]}])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE recipients SET position = 5 - position")
    conn.commit()
    conn.close()
    [item] = read()
    assert item.text.split("\n")[1] == "To: b@x.com, a@x.com"


@pytest.mark.parametrize("name, address, shown", [
    ("Sam Lee", "sam@example.com", "Sam Lee <sam@example.com>"),
    ("", "sam@example.com", "sam@example.com"),
    ("sam@example.com", "SAM@example.com", "sam@example.com"),
    ('"Lee, Sam"', "sam@example.com", "Lee, Sam <sam@example.com>"),
    ("Sam", "", "Sam"),
    (None, None, ""),
])
def test_person(name, address, shown):
    assert mail.person(name, address) == shown


def test_unknown_sender(hearth_home):
    db = make_mail(hearth_home, [{"id": 1, "summary": "x"}])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET sender = 999")
    conn.commit()
    conn.close()
    [item] = read()
    assert item.text.startswith("From: unknown sender\n")


# --- database shape -------------------------------------------------------------------------

def test_empty_database(hearth_home):
    make_mail(hearth_home, [])
    assert source().read(None).items == []


@pytest.mark.parametrize("table", ["messages", "subjects", "addresses", "mailboxes"])
def test_missing_required_table(hearth_home, table):
    db = make_mail(hearth_home, [{"id": 1, "summary": "x"}])
    conn = sqlite3.connect(db)
    conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()
    with pytest.raises(SourceUnavailable) as e:
        source().read(None)
    assert e.value.status == "unsupported Mail database"


def test_missing_required_column(hearth_home):
    db = db_path(hearth_home)
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA.replace("date_received INTEGER,", ""))
    conn.close()
    with pytest.raises(SourceUnavailable) as e:
        source().read(None)
    assert e.value.status == "unsupported Mail database"


def test_optional_tables_may_be_missing(hearth_home):
    db = make_mail(hearth_home, [{"id": 1, "ts": NOW - HOUR, "summary": "gone",
                                  "to": ["a@x.com"]}], labels=[(1, 6)])
    conn = sqlite3.connect(db)
    for table in ("recipients", "labels", "summaries", "message_global_data"):
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()
    write_emlx(hearth_home, 1, rfc822("body"))
    [item] = read()
    assert item.text == f"From: Sam Lee <sam@example.com>\nDate: {when(NOW - HOUR)}\n\nbody"
    assert item.meta["mailbox"] == "INBOX"


def test_minimal_schema(hearth_home):
    db = db_path(hearth_home)
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript(f"""
        CREATE TABLE messages (ROWID INTEGER PRIMARY KEY, subject INTEGER, sender INTEGER,
                               mailbox INTEGER, date_received INTEGER);
        CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
        CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT);
        CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);
        INSERT INTO subjects VALUES (1, 'Minimal');
        INSERT INTO addresses VALUES (1, 'a@x.com');
        INSERT INTO mailboxes VALUES (1, 'imap://acct/INBOX');
        INSERT INTO messages VALUES (1, 1, 1, 1, {int(NOW - HOUR)});
    """)
    conn.close()
    [item] = read()
    assert (item.title, item.text.split("\n")[0]) == ("Minimal", "From: a@x.com")


def test_not_a_database(hearth_home):
    db = db_path(hearth_home)
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not sqlite at all" * 100)
    with pytest.raises(SourceUnavailable) as e:
        source().read(None)
    assert e.value.status == "unsupported Mail database"


def test_missing_database(hearth_home):
    src = source()
    assert src.status() == NOT_FOUND
    assert src.path == db_path(hearth_home, "V10")
    with pytest.raises(SourceUnavailable) as e:
        src.read(None)
    assert e.value.status == NOT_FOUND


def test_newest_mail_version_is_used(hearth_home):
    make_mail(hearth_home, [{"id": 1, "summary": "V9"}], version="V9")
    assert source().path == db_path(hearth_home, "V9")
    make_mail(hearth_home, [{"id": 1, "summary": "V10"}], version="V10")
    (hearth_home / "Library" / "Mail" / "V11").mkdir()            # no database yet
    (hearth_home / "Library" / "Mail" / "Vx" / "MailData").mkdir(parents=True)
    src = source()
    assert src.path == db_path(hearth_home, "V10")
    assert src.status() == AVAILABLE
    assert read()[0].text.endswith("V10")


def test_keys_and_hashes_are_stable_across_runs(hearth_home):
    make_mail(hearth_home, [{"id": i, "ts": NOW - i * HOUR, "summary": f"s{i}"}
                            for i in (3, 1, 2)])
    write_emlx(hearth_home, 2, rfc822("body two"))
    first = [(i.key, i.content_hash) for i in read()]
    second = [(i.key, i.content_hash) for i in read()]
    assert first == second and [k for k, _ in first] == ["1", "2", "3"]


def test_live_database_is_untouched(hearth_home):
    db = make_mail(hearth_home, [{"id": 1, "summary": "x"}])
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    read()
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before
    assert sorted(os.listdir(db.parent)) == ["Envelope Index"]


# --- review fixes ---------------------------------------------------------------------------

@pytest.mark.parametrize("hostile", [
    "<" * 300_000,                                   # unclosed tags
    "<a " + "x" * 300_000,                           # one endless tag
    "<script>" + "<script>" * 100_000,               # nested hidden blocks, never closed
    "<!--" + "-" * 300_000,                          # an endless comment
    "<br" + " a" * 150_000,                          # a block tag that never ends
])
def test_html_to_text_is_fast_on_hostile_markup(hostile):
    """Review, high: the regex version could take minutes on one crafted email."""
    start = time.perf_counter()
    mail.html_text(hostile)
    assert time.perf_counter() - start < 2.0


def test_html_to_text_keeps_meaning():
    markup = ("<html><head><title>T</title><style>p{}</style></head><body>"
              "<p>Hi Sam,</p><div>Lunch &amp; a walk?<br>Fri 1pm</div>"
              "<script>track()</script><!-- hidden --><li>one</li></body></html>")
    text = mail.tidy(mail.html_text(markup))
    assert text == "Hi Sam,\n\nLunch & a walk?\nFri 1pm\n\none"


@pytest.mark.parametrize("url, skipped", [
    ("imap://me@host/Trash/Old", True),
    ("imap://me@host/INBOX.Junk.2024", True),
    ("imap://me@host/Deleted%20Items/Projects", True),
    ("imap://me@host/%5BGmail%5D/Spam", True),
    ("imap://me@host/Drafts", True),
    ("imap://me@host/Family/Drafts%20of%20the%20speech", False),
    ("imap://me@host/INBOX", False),
    ("imap://me@host/Projects/Trashed%20ideas", False),
])
def test_junk_and_trash_subfolders_are_skipped(url, skipped):
    assert mail.skipped_mailbox(url) is skipped
