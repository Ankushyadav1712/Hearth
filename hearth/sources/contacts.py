"""Resolve phone numbers / emails to contact names from the local AddressBook databases.

Read-only and best-effort: if the databases are missing or unreadable, handles stay as they are
(and are redacted later anyway).
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from .. import config
from .base import SourceUnavailable
from .sqlite_copy import has_table, open_copy

ADDRESSBOOK = "Library/Application Support/AddressBook"


def phone_key(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return digits[-10:] if len(digits) >= 7 else ""


def normalise(handle: str) -> str:
    handle = handle.strip()
    if "@" in handle:
        return handle.lower()
    return phone_key(handle)


class Contacts:
    def __init__(self, names: dict[str, str] | None = None):
        self.names = names or {}

    def name(self, handle: str | None) -> str | None:
        if not handle:
            return None
        return self.names.get(normalise(handle))

    @classmethod
    def load(cls, root: Path | None = None) -> "Contacts":
        root = root or config.home_dir() / ADDRESSBOOK
        dbs = list(root.glob("Sources/*/AddressBook-v22.abcddb"))
        dbs.append(root / "AddressBook-v22.abcddb")
        names: dict[str, str] = {}
        for db in dbs:
            if not db.exists():
                continue
            try:
                with open_copy(db) as conn:
                    names.update(_read(conn))
            except (SourceUnavailable, sqlite3.Error, OSError):
                continue
        return cls(names)


def _read(conn: sqlite3.Connection) -> dict[str, str]:
    if not has_table(conn, "ZABCDRECORD"):
        return {}
    people = {}
    for r in conn.execute(
        "SELECT Z_PK, ZFIRSTNAME, ZLASTNAME, ZORGANIZATION FROM ZABCDRECORD"
    ):
        full = " ".join(p for p in (r["ZFIRSTNAME"], r["ZLASTNAME"]) if p) or r["ZORGANIZATION"]
        if full:
            people[r["Z_PK"]] = full
    out: dict[str, str] = {}
    if has_table(conn, "ZABCDPHONENUMBER"):
        for r in conn.execute("SELECT ZOWNER, ZFULLNUMBER FROM ZABCDPHONENUMBER"):
            key = phone_key(r["ZFULLNUMBER"] or "")
            if key and r["ZOWNER"] in people:
                out[key] = people[r["ZOWNER"]]
    if has_table(conn, "ZABCDEMAILADDRESS"):
        for r in conn.execute("SELECT ZOWNER, ZADDRESS FROM ZABCDEMAILADDRESS"):
            if r["ZADDRESS"] and r["ZOWNER"] in people:
                out[r["ZADDRESS"].lower()] = people[r["ZOWNER"]]
    return out
