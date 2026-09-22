import json
import os
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest

from fakes import (attributed_body, make_addressbook, make_imessage, make_notes, make_whatsapp,
                   note_blob)
from hearth import cli, config, sources
from hearth.sources import base, chats, files, imessage, notes, whatsapp
from hearth.sources.contacts import Contacts
from hearth.sources.sqlite_copy import open_copy

NOW = time.time()
HOUR = 3600
DAY = 86400


def src_cfg(**kw):
    return config.SourceConfig(**kw)


# --- base -----------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [800_000_000, 800_000_000 * 10**6, 800_000_000 * 10**9])
def test_apple_time_resolutions(raw):
    assert base.apple_time(raw) == pytest.approx(800_000_000 + base.APPLE_EPOCH)


def test_apple_time_none():
    assert base.apple_time(None) is None


def test_clip():
    assert base.clip("  hi  ") == "hi"
    long = base.clip("x" * 9000)
    assert len(long) < 8100 and long.endswith("[…truncated]")


def test_probe(tmp_path):
    f = tmp_path / "db"
    assert base.probe(f) == base.NOT_FOUND
    f.write_bytes(b"x")
    assert base.probe(f) == base.AVAILABLE
    f.chmod(0)
    try:
        assert base.probe(f) == base.NEEDS_FDA
    finally:
        f.chmod(0o600)


def test_content_hash_changes_with_text():
    a = base.Item("files", "k", "file", "t", "one", 0)
    b = base.Item("files", "k", "file", "t", "two", 0)
    assert a.content_hash != b.content_hash


# --- sqlite copy ----------------------------------------------------------------------------

def test_open_copy_reads_wal_and_cleans_up(tmp_path):
    db = tmp_path / "live.sqlite"
    live = sqlite3.connect(db)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE t (v)")
    live.execute("INSERT INTO t VALUES ('in-wal')")
    live.commit()  # still in the -wal file; live connection keeps it open
    assert (tmp_path / "live.sqlite-wal").exists()

    with open_copy(db) as conn:
        assert conn.execute("SELECT v FROM t").fetchone()[0] == "in-wal"
        copy_dir = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent
        assert copy_dir != tmp_path
        assert oct(copy_dir.stat().st_mode & 0o777) == "0o700"
    assert not copy_dir.exists()
    live.close()


def test_open_copy_missing(tmp_path):
    with pytest.raises(sources.SourceUnavailable) as e:
        with open_copy(tmp_path / "nope.db"):
            pass
    assert e.value.status == sources.NOT_FOUND


# --- chats windowing & opt-in ---------------------------------------------------------------

def test_short_check_ins_merge_across_a_gap():
    chat = chats.Chat("c1", "Sam", ("+15551234567",), False)
    msgs = [
        chats.Message(1, NOW - 10 * HOUR, "Sam", "hi"),
        chats.Message(2, NOW - 10 * HOUR + 60, "Me", "hey"),
        chats.Message(3, NOW - HOUR, "Sam", "later " + "x" * 50),
        chats.Message(4, NOW - HOUR + 5, "Sam", "   "),
    ]
    [item] = chats.windows("imessage", chat, msgs)
    assert item.text.startswith("Sam: hi\nMe: hey\nSam: later")
    assert item.key == "c1:1" and item.meta["messages"] == 3
    assert item.title.startswith("Chat with Sam on ")


def test_substantial_conversations_split_on_a_gap():
    chat = chats.Chat("c1", "Sam", (), False)
    long = "planning details " * 40                       # ~680 chars
    msgs = [
        chats.Message(1, NOW - 10 * HOUR, "Sam", long),
        chats.Message(2, NOW - HOUR, "Me", "new topic"),
    ]
    items = chats.windows("imessage", chat, msgs)
    assert [i.key for i in items] == ["c1:1", "c1:2"]


def test_windows_never_span_more_than_three_days():
    chat = chats.Chat("c1", "Sam", (), False)
    msgs = [chats.Message(i, NOW + i * 86400, "Sam", "ok") for i in range(5)]
    items = chats.windows("imessage", chat, msgs)
    assert len(items) == 2 and items[0].meta["messages"] == 4


def test_windows_cap_messages_and_long_messages():
    chat = chats.Chat("g", "Team", (), True)
    msgs = [chats.Message(i, NOW + i, "A", "y" * 2000) for i in range(3)]
    items = chats.windows("whatsapp", chat, msgs)
    assert all(len(line) <= chats.MAX_MESSAGE_CHARS + 5
               for i in items for line in i.text.split("\n"))
    many = [chats.Message(i, NOW + i, "A", "ok") for i in range(200)]
    assert len(chats.windows("whatsapp", chat, many)) == 3
    assert items[0].title.startswith("Group chat with Team")


@pytest.mark.parametrize("include, expected", [
    ([], False),
    (["sam"], True),
    (["+1 (555) 123-4567"], True),
    (["5551234567"], True),
    (["555"], False),
    (["iMessage;-;+15551234567"], True),
    (["Bob"], False),
])
def test_matches(include, expected):
    chat = chats.Chat("iMessage;-;+15551234567", "Sam", ("+15551234567",), False)
    assert chats.matches(chat, include) is expected


def test_cursor_roundtrip_and_garbage():
    assert chats.load_cursor(chats.dump_cursor({"a": 3})) == {"a": 3}
    assert chats.load_cursor(None) == {}
    assert chats.load_cursor("not json") == {}
    assert chats.load_cursor("[1,2]") == {}
    assert chats.load_cursor('{"a": "x"}') == {}


# --- files ----------------------------------------------------------------------------------

def make_docx(path: Path, paragraphs: list[str]):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml",
                   f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>')


def minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


@pytest.fixture
def docs(hearth_home):
    root = hearth_home / "Documents"
    (root / "Trips").mkdir(parents=True)
    (root / "Trips" / "lisbon.md").write_text("# Lisbon\nFlights booked for October with Sam.")
    (root / "notes.txt").write_text("Remember to renew the gym membership next week.")
    (root / "tiny.txt").write_text("hi")
    (root / "photo.jpg").write_bytes(b"\xff\xd8")
    (root / ".secret.txt").write_text("hidden file should be skipped entirely")
    make_docx(root / "report.docx", ["Quarterly report", "Revenue grew nicely this quarter."])
    (root / "invoice.pdf").write_bytes(minimal_pdf("Invoice total due on the 30th of September"))
    proj = root / "myapp"
    proj.mkdir()
    (proj / "package.json").write_text("{}")
    (proj / "README.md").write_text("A code project readme that must be skipped.")
    hidden = root / ".cache"
    hidden.mkdir()
    (hidden / "cached.md").write_text("cache contents should be skipped entirely")
    deep = root / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "deep.md").write_text("too deep to be read by the walker at all")
    return root


def files_source(root, limit=500, now=None):
    # Tests date files a few seconds ahead (so their mtime outweighs the ctime they were just
    # given); the scan's clock is set an hour ahead so those dates count as the past.
    return files.FilesSource(src_cfg(enabled=True, paths=[str(root)], max_files_per_run=limit),
                             now=time.time() + 3600 if now is None else now)


def test_files_reads_supported_documents(docs):
    batch = files_source(docs).read(None)
    by_name = {i.title: i for i in batch.items}
    assert set(by_name) == {"lisbon.md", "notes.txt", "report.docx", "invoice.pdf"}
    assert "Revenue grew" in by_name["report.docx"].text
    assert "Invoice total" in by_name["invoice.pdf"].text
    assert by_name["lisbon.md"].kind == "file"
    assert by_name["lisbon.md"].key == str(docs / "Trips" / "lisbon.md")
    assert files.marks(batch.cursor)[0] >= max(i.ts for i in batch.items)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_files_reach_back_until_everything_has_been_read_once(tmp_path, limit):
    """The first run takes the newest documents; the runs after it reach further back, a slice
    at a time, so nothing in the folder is left unread for ever. Every cap is tried, because a
    cap landing inside a group of documents sharing a change time would strand the rest."""
    root = tmp_path / "Documents"
    root.mkdir()
    base = time.time() + 300
    for i in range(6):
        doc = root / f"doc{i}.md"
        doc.write_text(f"Document {i}, long enough to be worth keeping at all.")
        os.utime(doc, (base + i, base + i))
    src = files_source(root, limit=limit, now=base + 1000)

    seen, cursor = [], None
    for _ in range(10):
        batch = src.read(cursor)
        seen += [i.title for i in batch.items]
        cursor = batch.cursor
    assert sorted(seen) == sorted(f"doc{i}.md" for i in range(6))     # all of them, once each
    assert len(seen) == len(set(seen))
    assert src.read(cursor).items == []                               # and then it is quiet


def test_files_reach_back_even_when_something_new_turned_up(tmp_path):
    """A few new documents most days is the normal state of a Downloads folder. If reaching
    back waited for a day with nothing new, the backlog would sit where it is for ever."""
    root = tmp_path / "Documents"
    root.mkdir()
    base = time.time() + 300
    for i in range(5):
        doc = root / f"doc{i}.md"
        doc.write_text(f"Document {i}, long enough to be worth keeping at all.")
        os.utime(doc, (base + i, base + i))
    src = files_source(root, limit=2, now=base + 1000)
    cursor = src.read(None).cursor                     # reads doc4 and doc3

    fresh = root / "arrived.md"                        # something new, as happens most days
    fresh.write_text("Arrived today, long enough to be worth keeping at all.")
    os.utime(fresh, (base + 50, base + 50))

    batch = src.read(cursor)
    titles = [i.title for i in batch.items]
    assert "arrived.md" in titles                      # the new one first
    assert any(t.startswith("doc") for t in titles)    # and the run's leftover room reaches back


def test_files_sharing_a_change_time_at_the_first_cap_are_not_stranded(tmp_path):
    """Documents copied in together share a change time exactly. If the first run's cap lands
    inside such a group, whatever is left sits on the mark behind — newer than nothing, older
    than nothing — and would never be read again."""
    root = tmp_path / "Documents"
    root.mkdir()
    base = time.time() + 300
    (root / "newest.md").write_text("The newest document, long enough to keep.")
    os.utime(root / "newest.md", (base + 100, base + 100))
    for i in range(3):
        doc = root / f"same{i}.md"
        doc.write_text(f"Copied in together, number {i}, long enough to keep.")
        os.utime(doc, (base, base))                      # one time, to the last decimal
    src = files_source(root, limit=2, now=base + 1000)   # the cap lands inside the group

    seen, cursor = [], None
    for _ in range(6):
        batch = src.read(cursor)
        seen += [i.title for i in batch.items]
        cursor = batch.cursor
    assert sorted(seen) == ["newest.md", "same0.md", "same1.md", "same2.md"]


def test_files_do_not_reach_back_further_than_days(tmp_path):
    """`days` is what stops reaching back: how much of the past is worth reading at all."""
    root = tmp_path / "Documents"
    root.mkdir()
    now = time.time() + 400 * DAY            # the scan happens long after these were written
    for name, when in (("recent.md", now - 10 * DAY), ("ancient.md", time.time())):
        doc = root / name
        doc.write_text("Long enough to be worth keeping at all, this one.")
        os.utime(doc, (when, when))          # ancient.md keeps the time it was really made
    cfg = src_cfg(enabled=True, paths=[str(root)], max_files_per_run=1, days=365)
    src = files.FilesSource(cfg, now=now)

    seen, cursor = [], None
    for _ in range(4):
        batch = src.read(cursor)
        seen += [i.title for i in batch.items]
        cursor = batch.cursor
    assert seen == ["recent.md"]                      # the one from 400 days ago is left alone


def test_a_files_cursor_from_before_there_were_two_marks_still_works(docs):
    """It says how far forward the source had got, and nothing about how far back, so reaching
    back starts from there."""
    src = files_source(docs)
    first = src.read(None)
    old_style = repr(files.marks(first.cursor)[0])
    again = src.read(old_style)
    assert files.marks(again.cursor)[0] == pytest.approx(files.marks(first.cursor)[0])


def test_files_leaves_icloud_only_documents_alone(docs, monkeypatch):
    """Opening a document iCloud keeps only online would download it. A real (harmless) user
    flag stands in for SF_DATALESS, which only iCloud can set."""
    import stat
    monkeypatch.setattr(files, "SF_DATALESS", stat.UF_NODUMP)
    online = docs / "online.md"
    online.write_text("Kept in iCloud only: reading this would download it.")
    os.chflags(online, stat.UF_NODUMP)
    opened = []
    real = files.read_text
    monkeypatch.setattr(files, "read_text", lambda p: opened.append(p.name) or real(p))
    src = files_source(docs)
    batch = src.read(None)
    assert "online.md" not in {i.title for i in batch.items} and "online.md" not in opened
    assert batch.notes == ["1 document(s) are only in iCloud, so they were left there "
                           "(opening them would download them)."]
    assert src.read(batch.cursor).notes == []        # told once, not every run


def test_files_says_when_macos_blocks_a_document(docs, monkeypatch):
    real = files.read_text

    def blocked(p):
        if p.name == "notes.txt":
            raise PermissionError(1, "Operation not permitted")
        return real(p)
    monkeypatch.setattr(files, "read_text", blocked)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    batch = files_source(docs).read(None)
    assert "notes.txt" not in {i.title for i in batch.items}
    [note] = batch.notes
    assert note.startswith("1 document(s) couldn't be opened because macOS blocked access")
    assert "iTerm" in note and "notes" not in note


def test_files_a_document_dated_far_ahead_waits_instead_of_blocking(docs):
    now = time.time() + 5
    wrong = docs / "wrong-clock.md"
    wrong.write_text("A document from a machine whose clock is years ahead.")
    os.utime(wrong, (now + 10 * 86400, now + 10 * 86400))
    src = files_source(docs, now=now)
    batch = src.read(None)
    assert "wrong-clock.md" not in {i.title for i in batch.items}
    assert files.marks(batch.cursor)[0] <= now
    fresh = docs / "fresh.md"
    fresh.write_text("Written the next day, and it must still be read.")
    later = files_source(docs, now=now + 86400).read(batch.cursor)
    assert "fresh.md" in {i.title for i in later.items}


def test_files_equal_times_at_the_cap_are_read_together(docs):
    src = files_source(docs, limit=1)
    cursor = src.read(None).cursor
    t = files.marks(cursor)[0] + 10
    for name in ("x.md", "y.md"):
        p = docs / name
        p.write_text(f"Document {name} with enough text to keep.")
        os.utime(p, (t, t))
    batch = src.read(cursor)
    assert sorted(i.title for i in batch.items) == ["x.md", "y.md"]


def test_files_incremental(docs):
    src = files_source(docs)
    first = src.read(None)
    assert src.read(first.cursor).items == []
    new = docs / "fresh.md"
    new.write_text("A brand new note about the dentist appointment.")
    future = files.marks(first.cursor)[0] + 10
    os.utime(new, (future, future))
    second = src.read(first.cursor)
    assert [i.title for i in second.items] == ["fresh.md"]
    assert files.marks(second.cursor)[0] >= future


def test_files_first_run_cap_prefers_newest(docs):
    newest = docs / "newest.md"
    newest.write_text("The most recent document of them all.")
    t = time.time() + 100
    os.utime(newest, (t, t))
    batch = files_source(docs, limit=1).read(None)
    assert [i.title for i in batch.items] == ["newest.md"]


def test_files_incremental_cap_is_oldest_first(docs):
    src = files_source(docs, limit=1)
    cursor = src.read(None).cursor
    base_t = files.marks(cursor)[0]
    for i, name in enumerate(["b.md", "a.md"]):
        p = docs / name
        p.write_text(f"Document {name} with enough text to keep.")
        os.utime(p, (base_t + 10 + i, base_t + 10 + i))
    first = src.read(cursor)
    second = src.read(first.cursor)
    assert [i.title for i in first.items] == ["b.md"]
    assert [i.title for i in second.items] == ["a.md"]


def test_files_bad_documents_are_skipped(hearth_home):
    root = hearth_home / "Docs"
    root.mkdir()
    (root / "broken.pdf").write_bytes(b"%PDF-1.4 garbage")
    (root / "broken.docx").write_bytes(b"not a zip")
    assert files_source(root).read(None).items == []


def test_files_status(hearth_home):
    assert files_source(hearth_home / "missing").status() == sources.NOT_FOUND
    (hearth_home / "Documents").mkdir()
    assert files_source(hearth_home / "Documents").status() == sources.AVAILABLE
    assert files.FilesSource(src_cfg(paths=[])).status() == sources.NOT_FOUND


def test_files_empty_folder_keeps_cursor(hearth_home):
    (hearth_home / "Empty").mkdir()
    assert files.marks(files_source(hearth_home / "Empty").read("5.0").cursor) == (5.0, 5.0)


# --- notes ----------------------------------------------------------------------------------

def test_note_text_decoding():
    assert notes.note_text(note_blob("Hello￼ world")) == "Hello world"
    assert notes.note_text(None) is None
    assert notes.note_text(b"not gzip") is None
    import gzip
    assert notes.note_text(gzip.compress(b"\xff\xff\xff")) is None


def test_protobuf_fields():
    from fakes import pb_bytes, pb_int
    parsed = notes.fields(pb_int(1, 300) + pb_bytes(2, b"abc"))
    assert parsed == [(1, 0, 300), (2, 2, b"abc")]
    with pytest.raises(notes.ProtoError):
        notes.fields(b"\x12\x05ab")


@pytest.fixture
def notes_db(hearth_home):
    return make_notes(hearth_home / notes.STORE, [
        {"title": "Groceries", "text": "Groceries\nmilk, eggs", "ts": NOW - 3 * DAY},
        {"title": "Diary", "text": "private", "ts": NOW - DAY, "locked": 1},
        {"title": "Old", "text": "deleted", "ts": NOW - DAY, "deleted": 1},
        {"title": "Trash", "text": "in trash", "ts": NOW - DAY, "trash": True},
        {"title": None, "text": "Untitled first line\nbody", "ts": NOW - 2 * DAY},
        {"title": "Corrupt", "blob": b"\x00\x01", "ts": NOW - 4 * DAY},
    ])


def test_notes_skips_locked_deleted_and_corrupt(notes_db):
    src = notes.NotesSource(src_cfg(enabled=True))
    assert src.status() == sources.AVAILABLE
    batch = src.read(None)
    assert [i.title for i in batch.items] == ["Untitled first line", "Groceries"]
    assert batch.items[1].text == "Groceries\nmilk, eggs"
    assert batch.items[1].meta == {"folder": "Notes"}
    # Locked / deleted notes are filtered in SQL, so they never move the cursor.
    assert files.marks(batch.cursor)[0] == pytest.approx(NOW - 2 * DAY, abs=1)


def test_notes_incremental(notes_db):
    src = notes.NotesSource(src_cfg(enabled=True))
    cursor = src.read(None).cursor
    assert src.read(cursor).items == []
    conn = sqlite3.connect(notes_db)
    conn.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZMODIFICATIONDATE1=? WHERE Z_PK=1",
                 (base.to_apple_time(NOW),))
    conn.commit()
    conn.close()
    assert [i.title for i in src.read(cursor).items] == ["Groceries"]


def test_notes_missing_db(hearth_home):
    src = notes.NotesSource(src_cfg(enabled=True))
    assert src.status() == sources.NOT_FOUND
    with pytest.raises(sources.SourceUnavailable):
        src.read(None)


def test_notes_unsupported_schema(hearth_home):
    path = hearth_home / notes.STORE
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ZICCLOUDSYNCINGOBJECT (Z_PK INTEGER)")
    conn.execute("CREATE TABLE ZICNOTEDATA (Z_PK INTEGER, ZNOTE INTEGER, ZDATA BLOB)")
    conn.commit()
    conn.close()
    with pytest.raises(sources.SourceUnavailable, match="unsupported"):
        notes.NotesSource(src_cfg()).read(None)


# --- contacts -------------------------------------------------------------------------------

def test_contacts_lookup(hearth_home):
    make_addressbook(hearth_home / "Library/Application Support/AddressBook", [
        {"first": "Sam", "last": "Lee", "phones": ["+1 (555) 123-4567"],
         "emails": ["Sam@Example.com"]},
        {"org": "Dentist", "phones": ["020 7183 8750"]},
    ])
    c = Contacts.load()
    assert c.name("+15551234567") == "Sam Lee"
    assert c.name("sam@example.com") == "Sam Lee"
    assert c.name("+44 20 7183 8750") == "Dentist"
    assert c.name("+19999999999") is None
    assert c.name(None) is None


def test_contacts_missing_is_empty(hearth_home):
    assert Contacts.load().names == {}


# --- iMessage -------------------------------------------------------------------------------

def test_decode_attributed_body():
    assert imessage.decode_attributed_body(attributed_body("hello there")) == "hello there"
    long = "é" * 200
    assert imessage.decode_attributed_body(attributed_body(long)) == long
    assert imessage.decode_attributed_body(None) is None
    assert imessage.decode_attributed_body(b"no marker") is None
    assert imessage.decode_attributed_body(attributed_body("abc")[:-40]) is None


IM_CHATS = [
    {"id": 1, "guid": "iMessage;-;+15551234567", "identifier": "+15551234567",
     "handles": ["+15551234567"]},
    {"id": 2, "guid": "iMessage;+;chat99", "identifier": "chat99", "name": "Family",
     "group": True, "handles": ["+15550000001", "mom@example.com"]},
    {"id": 3, "guid": "iMessage;-;+15559999999", "identifier": "+15559999999",
     "handles": ["+15559999999"]},
]


def im_messages():
    return [
        {"id": 1, "chat": 1, "ts": NOW - 2 * HOUR, "text": "Dinner Friday?",
         "handle": "+15551234567"},
        {"id": 2, "chat": 1, "ts": NOW - 2 * HOUR + 60, "body": attributed_body("Yes! 7pm"),
         "me": True},
        {"id": 3, "chat": 1, "ts": NOW - 2 * HOUR + 90, "text": "Loved “Yes! 7pm”",
         "handle": "+15551234567", "tapback": True},
        {"id": 4, "chat": 2, "ts": NOW - HOUR, "text": "Grandma's birthday Sunday",
         "handle": "mom@example.com"},
        {"id": 5, "chat": 3, "ts": NOW - HOUR, "text": "stranger danger",
         "handle": "+15559999999"},
        {"id": 6, "chat": 1, "ts": NOW - 200 * DAY, "text": "ancient", "handle": "+15551234567"},
    ]


@pytest.fixture
def contacts():
    return Contacts({"5551234567": "Sam Lee", "mom@example.com": "Mom"})


def im_source(include, contacts, path, days=90):
    return imessage.IMessageSource(src_cfg(enabled=True, include_chats=include, days=days),
                                   path=path, contacts=contacts)


@pytest.mark.parametrize("ns", [True, False])
def test_imessage_reads_only_opted_in_chats(tmp_path, contacts, ns):
    db = make_imessage(tmp_path / "chat.db", IM_CHATS, im_messages(), nanoseconds=ns)
    batch = im_source(["Sam Lee", "Family"], contacts, db).read(None)
    by_chat = {i.meta["chat"]: i for i in batch.items}
    assert set(by_chat) == {"Sam Lee", "Family"}
    assert by_chat["Sam Lee"].text == "Sam Lee: Dinner Friday?\nMe: Yes! 7pm"
    assert by_chat["Family"].text == "Mom: Grandma's birthday Sunday"
    assert by_chat["Family"].meta["group"] is True
    assert "stranger" not in json.dumps([i.text for i in batch.items])
    assert json.loads(batch.cursor)["seen"] == {"iMessage;-;+15551234567": 2,
                                               "iMessage;+;chat99": 4}


def test_imessage_no_opt_in_reads_nothing(tmp_path, contacts):
    db = make_imessage(tmp_path / "chat.db", IM_CHATS, im_messages())
    batch = im_source([], contacts, db).read(None)
    assert batch.items == [] and batch.cursor is None


def test_imessage_incremental_and_late_opt_in(tmp_path, contacts):
    db = make_imessage(tmp_path / "chat.db", IM_CHATS, im_messages())
    first = im_source(["Sam Lee"], contacts, db).read(None)
    assert im_source(["Sam Lee"], contacts, db).read(first.cursor).items == []

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO message VALUES (7, 'g7', 'See you!', NULL, ?, 0, 1, 0)",
                 (int(base.to_apple_time(NOW) * 1e9),))
    conn.execute("INSERT INTO chat_message_join VALUES (1, 7)")
    conn.commit()
    conn.close()

    later = im_source(["Sam Lee", "Family"], contacts, db).read(first.cursor)
    texts = sorted(i.text for i in later.items)
    assert texts == ["Mom: Grandma's birthday Sunday", "Sam Lee: See you!"]


def test_imessage_list_chats(tmp_path, contacts):
    db = make_imessage(tmp_path / "chat.db", IM_CHATS, im_messages())
    rows = im_source(["family"], contacts, db).list_chats()
    summary = {c.name: (n, inc) for c, n, inc in rows}
    assert summary["Family"] == (1, True)
    assert summary["Sam Lee"] == (3, False)  # tapback counted, ancient message not
    assert summary["+15559999999"] == (1, False)


# --- WhatsApp -------------------------------------------------------------------------------

WA_SESSIONS = [
    {"id": 1, "jid": "15551234567@s.whatsapp.net", "name": "Sam"},
    {"id": 2, "jid": "120363@g.us", "name": "Hiking Crew", "group": True},
    {"id": 3, "jid": "15550001111@s.whatsapp.net"},
]


def wa_messages():
    return [
        {"id": 1, "chat": 1, "ts": NOW - HOUR, "text": "Running late"},
        {"id": 2, "chat": 1, "ts": NOW - HOUR + 30, "text": "no worries", "me": True},
        {"id": 3, "chat": 1, "ts": NOW - HOUR + 40, "text": None, "type": 1},
        {"id": 4, "chat": 2, "ts": NOW - HOUR, "text": "Trail at 8?", "member": 10},
        {"id": 5, "chat": 2, "ts": NOW - HOUR + 5, "text": "I'm in",
         "from": "15552223333@s.whatsapp.net"},
        {"id": 6, "chat": 2, "ts": NOW - HOUR + 9, "text": "Me too",
         "from": "15554445555@s.whatsapp.net"},
        {"id": 7, "chat": 3, "ts": NOW - HOUR, "text": "unknown number"},
        {"id": 8, "chat": 1, "ts": NOW - 100 * DAY, "text": "old"},
    ]


def wa_source(include, path, contacts=None):
    return whatsapp.WhatsAppSource(src_cfg(enabled=True, include_chats=include), path=path,
                                   contacts=contacts or Contacts({"5554445555": "Priya"}))


@pytest.fixture
def wa_db(tmp_path):
    return make_whatsapp(
        tmp_path / "ChatStorage.sqlite", WA_SESSIONS, wa_messages(),
        members=[{"id": 10, "jid": "15556667777@s.whatsapp.net", "name": "Alex"}],
        push={"15552223333@s.whatsapp.net": "Jo"},
    )


def test_whatsapp_reads_opted_in_chats_with_names(wa_db):
    batch = wa_source(["Sam", "hiking crew"], wa_db).read(None)
    by_chat = {i.meta["chat"]: i.text for i in batch.items}
    assert by_chat == {
        "Sam": "Sam: Running late\nMe: no worries",
        "Hiking Crew": "Alex: Trail at 8?\nJo: I'm in\nPriya: Me too",
    }
    assert json.loads(batch.cursor)["seen"] == {"15551234567@s.whatsapp.net": 2,
                                               "120363@g.us": 6}


def test_whatsapp_incremental(wa_db):
    first = wa_source(["Sam"], wa_db).read(None)
    assert wa_source(["Sam"], wa_db).read(first.cursor).items == []


def test_whatsapp_list_chats_and_number_opt_in(wa_db):
    rows = wa_source(["+1 555 000 1111"], wa_db).list_chats()
    summary = {c.name: (n, inc) for c, n, inc in rows}
    assert summary["+15550001111"] == (1, True)
    assert summary["Sam"] == (3, False)


def test_whatsapp_missing(tmp_path):
    src = wa_source(["Sam"], tmp_path / "none.sqlite")
    assert src.status() == sources.NOT_FOUND


# --- registry & CLI -------------------------------------------------------------------------

def test_build_only_enabled():
    cfg = config.load()
    assert set(sources.build(cfg)) == {"files"}
    assert set(sources.build(cfg, include_disabled=True)) == set(sources.REGISTRY)


def test_cli_sources_status(capsys, docs):
    assert cli.main(["sources"]) == 0
    out = capsys.readouterr().out
    assert "on   files     available" in out
    assert "off  imessage  not found" in out


def test_cli_sources_preview_is_redacted(capsys, hearth_home):
    root = hearth_home / "Documents"
    root.mkdir()
    (root / "contact.txt").write_text("Call Sam on +1 415 555 0134 about the lease.")
    assert cli.main(["sources", "preview", "files"]) == 0
    out = capsys.readouterr().out
    assert "1 item(s)" in out and "[PHONE_1]" in out and "555 0134" not in out


def test_cli_sources_chats(capsys, hearth_home, contacts, monkeypatch):
    make_imessage(hearth_home / imessage.DB, IM_CHATS, im_messages())
    monkeypatch.setattr(Contacts, "load", classmethod(lambda cls, root=None: contacts))
    assert cli.main(["sources", "chats", "imessage"]) == 0
    out = capsys.readouterr().out
    assert "Family" in out and "Sam Lee" in out


def test_cli_sources_errors(capsys, hearth_home):
    assert cli.main(["sources", "chats", "files"]) == 2
    assert cli.main(["sources", "preview", "email"]) == 2
    assert cli.main(["sources", "preview", "notes"]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_sources_needs_fda_hint(capsys, hearth_home):
    path = hearth_home / notes.STORE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    path.chmod(0)
    try:
        assert cli.main(["sources", "preview", "notes"]) == 1
    finally:
        path.chmod(0o600)
    assert "Full Disk Access" in capsys.readouterr().err


def test_whatsapp_real_world_session_and_message_types(tmp_path):
    """Types seen in a real ChatStorage.sqlite: communities are groups; Status stories,
    Channels and broadcast lists are not conversations; link messages carry text."""
    db = make_whatsapp(tmp_path / "wa.sqlite", [
        {"id": 1, "jid": "15551234567@s.whatsapp.net", "name": "Sam"},
        {"id": 2, "jid": "12036@g.us", "name": "Neighbours", "type": 4},
        {"id": 3, "jid": "status@broadcast", "name": "Status", "type": 3},
        {"id": 4, "jid": "1203@newsletter", "name": "Tech News", "type": 5},
        {"id": 5, "jid": "123@broadcast", "name": "Party list", "type": 2},
        {"id": 6, "jid": "987654321012345@lid", "name": "Priya"},
    ], [
        {"id": 1, "chat": 1, "ts": NOW - HOUR, "text": "see https://example.com/menu", "type": 7},
        {"id": 2, "chat": 1, "ts": NOW - HOUR + 5, "text": "Sam added Priya", "type": 6},
        {"id": 3, "chat": 2, "ts": NOW - HOUR, "text": "Bin day moved to Tuesday"},
        {"id": 4, "chat": 3, "ts": NOW - HOUR, "text": "story text"},
        {"id": 5, "chat": 4, "ts": NOW - HOUR, "text": "channel post"},
        {"id": 6, "chat": 5, "ts": NOW - HOUR, "text": "broadcast"},
        {"id": 7, "chat": 6, "ts": NOW - HOUR, "text": "Coffee tomorrow?"},
    ])
    everything = ["Sam", "Neighbours", "Status", "Tech News", "Party list", "Priya"]
    src = whatsapp.WhatsAppSource(src_cfg(enabled=True, include_chats=everything), path=db,
                                  contacts=Contacts({}))
    names = {c.name: c.is_group for c, _, _ in src.list_chats()}
    assert names == {"Sam": False, "Neighbours": True, "Priya": False}

    by_chat = {i.meta["chat"]: i for i in src.read(None).items}
    assert set(by_chat) == {"Sam", "Neighbours", "Priya"}
    assert by_chat["Sam"].text == "Sam: see https://example.com/menu"   # link kept, notice not
    assert by_chat["Neighbours"].meta["group"] is True


@pytest.mark.parametrize("jid, shown", [
    ("15551234567@s.whatsapp.net", "+15551234567"),
    ("987654321012345@lid", "WhatsApp user"),
    ("", "WhatsApp user"),
    (None, "WhatsApp user"),
])
def test_whatsapp_display_id(jid, shown):
    assert whatsapp.display_id(jid) == shown


def test_unnamed_senders_are_redactable(tmp_path):
    """A bare digit run is not treated as a phone number by the redactor, so unnamed senders
    must be shown in a form it recognises."""
    from hearth import pii

    db = make_whatsapp(tmp_path / "wa.sqlite",
                       [{"id": 1, "jid": "1203@g.us", "name": "Club", "group": True}],
                       [{"id": 1, "chat": 1, "ts": NOW - HOUR, "text": "hello",
                         "from": "15552223333@s.whatsapp.net"}])
    src = whatsapp.WhatsAppSource(src_cfg(enabled=True, include_chats=["Club"]), path=db,
                                  contacts=Contacts({}))
    [item] = src.read(None).items
    assert item.text == "+15552223333: hello"
    assert pii.Redactor().redact(item.text).text == "[PHONE_1]: hello"


def test_whatsapp_mentions_become_names(tmp_path):
    db = make_whatsapp(
        tmp_path / "wa.sqlite",
        [{"id": 1, "jid": "1203@g.us", "name": "Club", "group": True}],
        [{"id": 1, "chat": 1, "ts": NOW - HOUR, "member": 10,
          "text": "congrats @987654321012345 and @15552223333, ping @111222333444555"}],
        members=[{"id": 10, "jid": "15556667777@s.whatsapp.net", "name": "Alex"},
                 {"id": 11, "jid": "987654321012345@lid", "name": "Priya"}],
        push={"15552223333@s.whatsapp.net": "Jo"},
    )
    src = whatsapp.WhatsAppSource(src_cfg(enabled=True, include_chats=["Club"]), path=db,
                                  contacts=Contacts({}))
    [item] = src.read(None).items
    assert item.text == "Alex: congrats @Priya and @Jo, ping @WhatsApp user"


# --- how much of a chat app is read -----------------------------------------------------------

def wa_mode(mode, path, contacts=None, **kw):
    return whatsapp.WhatsAppSource(src_cfg(enabled=True, chats=mode, **kw), path=path,
                                   contacts=contacts or Contacts({"5554445555": "Priya"}))


def chats_read(batch):
    return {i.meta["chat"] for i in batch.items}


def test_all_chats_leaves_out_a_number_you_have_never_answered(wa_db):
    """"all" is every conversation except the one-way ones: a number that has only ever written
    to you and isn't in Contacts, which is the shape a passcode or a delivery notice arrives in.
    Reading those would mean keeping them."""
    assert chats_read(wa_mode("all", wa_db).read(None)) == {"Sam", "Hiking Crew"}
    assert chats_read(wa_mode("everything", wa_db).read(None)) == {
        "Sam", "Hiking Crew", "+15550001111"}


def test_a_one_way_number_is_still_read_when_you_ask_for_it_by_name(wa_db):
    read = wa_mode("all", wa_db, include_chats=["15550001111"]).read(None)
    assert "+15550001111" in chats_read(read)


@pytest.mark.parametrize("mode, include", [("all", []), ("everything", []), ("listed", ["Sam"])])
def test_an_excluded_chat_is_never_read_whatever_the_mode(wa_db, mode, include):
    read = wa_mode(mode, wa_db, include_chats=include, exclude_chats=["Sam"]).read(None)
    assert "Sam" not in chats_read(read)


def test_the_listed_mode_still_reads_only_what_is_listed(wa_db):
    assert chats_read(wa_mode("listed", wa_db).read(None)) == set()
    assert chats_read(wa_mode("listed", wa_db, include_chats=["Sam"]).read(None)) == {"Sam"}


def test_a_backlog_is_read_over_several_runs_and_says_so(wa_db):
    """A year of chats can't be read in one night: each run takes what it can, says how much is
    left, and leaves the rest where the next run will find it."""
    seen, cursor, runs = set(), None, 0
    while runs < 6:
        batch = wa_mode("everything", wa_db, max_items=1).read(cursor)
        seen |= chats_read(batch)
        cursor, runs = batch.cursor, runs + 1
        if not batch.notes:
            break
        assert "catch up" in batch.notes[0]
    assert seen == {"Sam", "Hiking Crew", "+15550001111"}   # nothing lost on the way
    assert runs >= 3                                        # and taken a chat at a time


def test_the_catch_up_count_is_chats_with_something_unread(wa_db):
    """The number people read to know how long a catch-up will take. Counting every chat a run
    did not reach overstates it: a chat it skipped usually has nothing new in it at all."""
    cursor = None
    for _ in range(4):                                  # read every chat through
        batch = wa_mode("everything", wa_db, max_items=1).read(cursor)
        cursor = batch.cursor
    assert batch.notes == []

    conn = sqlite3.connect(wa_db)                       # one new message, in one chat only
    conn.execute("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?)",
                 (99, 1, 0, "one new line", base.to_apple_time(NOW), None, None, 0))
    conn.commit()
    conn.close()

    batch = wa_mode("everything", wa_db, max_items=1).read(cursor)
    assert [i.meta["chat"] for i in batch.items] == ["Sam"]     # the cap is reached on that one
    assert batch.notes == []                    # and the chats it skipped have nothing unread


def test_a_long_chat_is_read_a_slice_at_a_time(wa_db, monkeypatch):
    monkeypatch.setattr(whatsapp, "MESSAGES_PER_RUN", 1)
    first = wa_mode("listed", wa_db, include_chats=["Sam"]).read(None)
    assert first.notes and "catch up" in first.notes[0]
    second = wa_mode("listed", wa_db, include_chats=["Sam"]).read(first.cursor)
    said = " ".join(i.text for i in first.items + second.items)
    assert "Running late" in said and "no worries" in said   # the oldest first, then the rest


def test_a_chat_waiting_its_turn_does_not_fall_out_of_the_window(tmp_path, monkeypatch):
    """The `days` window moves forward every night. A chat whose turn comes later — because the
    run was full, or because it sits far down a long backlog — would otherwise find its unread
    messages behind the window by the time anything read them: gone, with nothing to say they
    were ever there. Where a chat is read from is settled the first time it could have been."""
    db = make_whatsapp(
        tmp_path / "ChatStorage.sqlite",
        [{"id": 1, "jid": "1@s.whatsapp.net", "name": "Ana"},
         {"id": 2, "jid": "2@s.whatsapp.net", "name": "Ben"}],
        [{"id": 1, "chat": 1, "ts": NOW - DAY, "text": "today", "me": True},
         {"id": 2, "chat": 2, "ts": NOW - 89 * DAY, "text": "days from the edge", "me": True}])

    monkeypatch.setattr(whatsapp.time, "time", lambda: NOW)
    first = wa_mode("all", db, max_items=1).read(None)      # full after Ana: Ben waits
    assert {i.meta["chat"] for i in first.items} == {"Ana"} and first.notes

    monkeypatch.setattr(whatsapp.time, "time", lambda: NOW + 5 * DAY)      # five nights later
    second = wa_mode("all", db, max_items=1).read(first.cursor)
    assert {i.meta["chat"] for i in second.items} == {"Ben"}   # still read, though 94 days old


def test_no_card_in_contacts_is_stored_as_zero_not_as_nothing(tmp_path):
    """WhatsApp writes 0 in ZCONTACTABID for a chat with no card in Contacts — every one of
    512 sessions on the Mac this was written for — so asking for "not null" would call the
    whole address book a contact and leave nobody out."""
    db = make_whatsapp(
        tmp_path / "ChatStorage.sqlite",
        [{"id": 1, "jid": "1@s.whatsapp.net", "name": "Bank"},              # abid 0: a stranger
         {"id": 2, "jid": "2@s.whatsapp.net", "name": "Ravi", "abid": 42}],  # a card in Contacts
        [{"id": 1, "chat": 1, "ts": NOW - DAY, "text": "Your code is 123456"},
         {"id": 2, "chat": 2, "ts": NOW - DAY, "text": "call me when you can"}])
    assert {i.meta["chat"] for i in wa_mode("all", db).read(None).items} == {"Ravi"}


def test_someone_you_answered_long_ago_is_not_a_stranger(tmp_path):
    """Whether a chat is one-way can't depend on today's date. A reply from before the window
    still means this is someone you talk to, so the chat goes on being read."""
    db = make_whatsapp(
        tmp_path / "ChatStorage.sqlite",
        [{"id": 1, "jid": "1@s.whatsapp.net", "name": "Ana"}],
        [{"id": 1, "chat": 1, "ts": NOW - 400 * DAY, "text": "sure, see you then", "me": True},
         {"id": 2, "chat": 1, "ts": NOW - DAY, "text": "are you there?"}])
    assert {i.meta["chat"] for i in wa_mode("all", db).read(None).items} == {"Ana"}


def test_a_cursor_written_before_there_were_two_maps_still_works(wa_db):
    """Older cursors are a plain chat → message-id map, and must go on meaning that."""
    old = json.dumps({"15551234567@s.whatsapp.net": 99})       # past every message Sam has
    batch = wa_mode("listed", wa_db, include_chats=["Sam"]).read(old)
    assert batch.items == []
    assert json.loads(batch.cursor)["seen"]["15551234567@s.whatsapp.net"] == 99


def test_the_chat_list_shows_what_this_mode_would_read(wa_db):
    listed = {c.name: read for c, _, read in wa_mode("all", wa_db).list_chats()}
    assert listed["Sam"] is True and listed["+15550001111"] is False


@pytest.mark.parametrize("term, expected", [
    ("iTerm.app", "iTerm"), ("Apple_Terminal", "Terminal"), ("vscode", "Visual Studio Code"),
    ("SomeNewTerm", "SomeNewTerm"),
])
def test_fda_app_names_the_terminal(monkeypatch, term, expected):
    monkeypatch.setenv("TERM_PROGRAM", term)
    assert expected in base.fda_app()


def test_fda_app_without_terminal_is_python(monkeypatch):
    """launchd jobs have no TERM_PROGRAM: macOS checks the Python executable itself."""
    import sys

    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    assert str(Path(sys.executable).resolve()) in base.fda_app()


def test_explain_messages(monkeypatch):
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    fda = base.explain(base.SourceUnavailable(base.NEEDS_FDA, "/a.db"))
    assert fda.startswith("needs Full Disk Access") and "iTerm" in fda and "restart" in fda
    assert base.explain(base.SourceUnavailable(base.NOT_FOUND, "/a.db")) == "not found: /a.db"


# --- shared defences (from the review of the Calendar/Reminders/Mail sources) -----------------

def test_open_copy_survives_invalid_utf8(tmp_path):
    db = tmp_path / "x.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES (CAST('ok ' || X'FF' AS TEXT))")
    conn.commit()
    conn.close()
    with open_copy(db) as c:
        assert c.execute("SELECT v FROM t").fetchone()[0] == "ok �"


def test_every_source_is_registered_and_off_by_default():
    assert set(sources.REGISTRY) == set(config.SOURCE_NAMES)
    cfg = config.load()
    assert [n for n in config.SOURCE_NAMES if cfg.source(n).enabled] == ["files"]
    for name in ("calendar", "reminders", "mail"):
        assert name in config.PROTECTED_SOURCES
