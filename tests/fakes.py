"""Stand-ins shared by the tests: launchctl, and builders for synthetic app databases (their
schemas mirror the columns Hearth reads)."""

from __future__ import annotations

import gzip
import sqlite3
import subprocess
from pathlib import Path

from hearth.sources.base import to_apple_time


class FakeLaunchctl:
    """Records launchctl invocations and returns a canned result. `loaded` answers `print`
    (None: the same as every other verb)."""

    def __init__(self, returncode=0, stderr="", loaded=None):
        self.calls = []
        self.returncode = returncode
        self.stderr = stderr
        self.loaded = loaded

    def __call__(self, args, **kw):
        self.calls.append(args)
        code = self.returncode
        if args[1] == "bootout":       # "not loaded" is normal and ignored
            code = 0 if self.returncode == 0 else 3
        if args[1] == "print" and self.loaded is not None:
            code = 0 if self.loaded else 113
        return subprocess.CompletedProcess(args, code, "", self.stderr)

    @property
    def verbs(self):
        return [a[1] for a in self.calls]


def pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_bytes(field: int, payload: bytes) -> bytes:
    return pb_varint(field << 3 | 2) + pb_varint(len(payload)) + payload


def pb_int(field: int, value: int) -> bytes:
    return pb_varint(field << 3) + pb_varint(value)


def note_blob(text: str) -> bytes:
    note = pb_int(1, 7) + pb_bytes(2, text.encode()) + pb_bytes(5, b"\x08\x01")
    doc = pb_int(1, 0) + pb_int(2, 1) + pb_bytes(3, note)
    return gzip.compress(pb_bytes(2, doc))


def attributed_body(text: str) -> bytes:
    raw = text.encode()
    if len(raw) < 0x80:
        length = bytes([len(raw)])
    else:
        length = b"\x81" + len(raw).to_bytes(2, "little")
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
        b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
        + length + raw + b"\x86\x84\x02iI\x01\x05\x92\x84\x84\x84\x0cNSDictionary\x00"
    )


def make_notes(path: Path, notes: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
            Z_PK INTEGER PRIMARY KEY, ZTITLE1 TEXT, ZTITLE2 TEXT, ZMODIFICATIONDATE1 REAL,
            ZISPASSWORDPROTECTED INTEGER, ZMARKEDFORDELETION INTEGER, ZFOLDER INTEGER,
            ZFOLDERTYPE INTEGER);
        CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB);
        INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE2, ZFOLDERTYPE) VALUES (100, 'Notes', 0);
        INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE2, ZFOLDERTYPE)
            VALUES (101, 'Recently Deleted', 1);
    """)
    for i, n in enumerate(notes, start=1):
        conn.execute(
            "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, ZTITLE1, ZMODIFICATIONDATE1, "
            "ZISPASSWORDPROTECTED, ZMARKEDFORDELETION, ZFOLDER) VALUES (?,?,?,?,?,?)",
            (i, n.get("title"), to_apple_time(n["ts"]), n.get("locked", 0),
             n.get("deleted", 0), 101 if n.get("trash") else 100),
        )
        conn.execute("INSERT INTO ZICNOTEDATA (ZNOTE, ZDATA) VALUES (?, ?)",
                     (i, n.get("blob", note_blob(n.get("text", "")))))
    conn.commit()
    conn.close()
    return path


def make_imessage(path: Path, chats: list[dict], messages: list[dict],
                  nanoseconds: bool = True) -> Path:
    """chats: {id, guid, identifier, name, group, handles}; messages: {id, chat, ts, text?,
    body?, me?, handle?, tapback?}"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, guid TEXT, chat_identifier TEXT,
                           display_name TEXT, style INTEGER);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT,
                              attributedBody BLOB, date INTEGER, is_from_me INTEGER,
                              handle_id INTEGER, associated_message_type INTEGER);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
    """)
    handles: dict[str, int] = {}

    def handle_id(h):
        if h not in handles:
            handles[h] = len(handles) + 1
            conn.execute("INSERT INTO handle VALUES (?, ?)", (handles[h], h))
        return handles[h]

    for c in chats:
        conn.execute("INSERT INTO chat VALUES (?,?,?,?,?)",
                     (c["id"], c["guid"], c["identifier"], c.get("name", ""),
                      43 if c.get("group") else 45))
        for h in c.get("handles", []):
            conn.execute("INSERT INTO chat_handle_join VALUES (?, ?)", (c["id"], handle_id(h)))
    for m in messages:
        date = to_apple_time(m["ts"])
        date = int(date * 1e9) if nanoseconds else int(date)
        conn.execute(
            "INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
            (m["id"], f"g{m['id']}", m.get("text"), m.get("body"), date,
             1 if m.get("me") else 0, handle_id(m["handle"]) if m.get("handle") else 0,
             2000 if m.get("tapback") else 0),
        )
        conn.execute("INSERT INTO chat_message_join VALUES (?, ?)", (m["chat"], m["id"]))
    conn.commit()
    conn.close()
    return path


def make_whatsapp(path: Path, sessions: list[dict], messages: list[dict],
                  members: list[dict] = (), push: dict[str, str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT,
                                     ZPARTNERNAME TEXT, ZSESSIONTYPE INTEGER,
                                     ZCONTACTABID INTEGER);
        CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER,
                                 ZISFROMME INTEGER, ZTEXT TEXT, ZMESSAGEDATE REAL,
                                 ZFROMJID TEXT, ZGROUPMEMBER INTEGER, ZMESSAGETYPE INTEGER);
        CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZMEMBERJID TEXT,
                                     ZCONTACTNAME TEXT);
        CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, ZJID TEXT, ZPUSHNAME TEXT);
    """)
    for s in sessions:
        kind = s.get("type", 1 if s.get("group") else 0)
        # A real database stores 0 for "no card in Contacts", never NULL.
        conn.execute("INSERT INTO ZWACHATSESSION VALUES (?,?,?,?,?)",
                     (s["id"], s["jid"], s.get("name"), kind, s.get("abid", 0)))
    for g in members:
        conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (?,?,?)",
                     (g["id"], g["jid"], g.get("name")))
    for jid, name in (push or {}).items():
        conn.execute("INSERT INTO ZWAPROFILEPUSHNAME (ZJID, ZPUSHNAME) VALUES (?, ?)", (jid, name))
    for m in messages:
        conn.execute(
            "INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?)",
            (m["id"], m["chat"], 1 if m.get("me") else 0, m.get("text"),
             to_apple_time(m["ts"]), m.get("from"), m.get("member"), m.get("type", 0)),
        )
    conn.commit()
    conn.close()
    return path


def make_addressbook(root: Path, people: list[dict]) -> Path:
    db = root / "Sources" / "ABC" / "AddressBook-v22.abcddb"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE ZABCDRECORD (Z_PK INTEGER PRIMARY KEY, ZFIRSTNAME TEXT, ZLASTNAME TEXT,
                                  ZORGANIZATION TEXT);
        CREATE TABLE ZABCDPHONENUMBER (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER,
                                       ZFULLNUMBER TEXT);
        CREATE TABLE ZABCDEMAILADDRESS (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER,
                                        ZADDRESS TEXT);
    """)
    for i, p in enumerate(people, start=1):
        conn.execute("INSERT INTO ZABCDRECORD VALUES (?,?,?,?)",
                     (i, p.get("first"), p.get("last"), p.get("org")))
        for phone in p.get("phones", []):
            conn.execute("INSERT INTO ZABCDPHONENUMBER (ZOWNER, ZFULLNUMBER) VALUES (?, ?)",
                         (i, phone))
        for email in p.get("emails", []):
            conn.execute("INSERT INTO ZABCDEMAILADDRESS (ZOWNER, ZADDRESS) VALUES (?, ?)",
                         (i, email))
    conn.commit()
    conn.close()
    return root
