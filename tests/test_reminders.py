import calendar
import gzip
import sqlite3
import time
import uuid
from pathlib import Path

import pytest

from fakes import pb_bytes, pb_int
from hearth import config, sources, triage
from hearth.sources import reminders
from hearth.sources.base import to_apple_time

DAY = 86400
NOW = float(calendar.timegm((2026, 9, 18, 12, 0, 0)))      # Fri 2026-09-18 12:00 UTC
LIST_ID, OTHER_LIST, DELETED_LIST = 10, 11, 12
ACCOUNT, INACTIVE_ACCOUNT, DELETED_ACCOUNT = 1, 2, 3


@pytest.fixture(autouse=True)
def india_time(monkeypatch):
    """A fixed zone without DST (UTC+05:30), so local-time output is predictable."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def title_doc(text: str) -> bytes:
    """ZTITLEDOCUMENT / ZNOTESDOCUMENT as real stores have it: gzip(version, document)."""
    note = pb_int(1, 7) + pb_bytes(2, text.encode()) + pb_bytes(5, b"\x08\x01")
    doc = pb_int(1, 0) + pb_int(2, 1) + pb_bytes(3, note)
    return gzip.compress(pb_int(1, 1) + pb_bytes(2, doc))


SCHEMA = """
    CREATE TABLE ZREMCDREMINDER (
        Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, Z_OPT INTEGER, ZTITLE VARCHAR,
        ZTITLEDOCUMENT BLOB, ZNOTES VARCHAR, ZNOTESDOCUMENT BLOB, ZDUEDATE TIMESTAMP,
        ZSTARTDATE TIMESTAMP, ZALLDAY INTEGER, ZCOMPLETED INTEGER, ZCOMPLETIONDATE TIMESTAMP,
        ZCREATIONDATE TIMESTAMP, ZLASTMODIFIEDDATE TIMESTAMP, ZMARKEDFORDELETION INTEGER,
        ZFLAGGED INTEGER, ZPRIORITY INTEGER, ZLIST INTEGER, ZPARENTREMINDER INTEGER,
        ZIDENTIFIER BLOB, ZTIMEZONE VARCHAR, ZACCOUNT INTEGER);
    CREATE TABLE ZREMCDBASELIST (
        Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZNAME VARCHAR, ZMARKEDFORDELETION INTEGER,
        ZSMARTLISTTYPE VARCHAR, ZISGROUP INTEGER, ZACCOUNT INTEGER);
    CREATE TABLE ZREMCDOBJECT (
        Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZMARKEDFORDELETION INTEGER, ZINACTIVE INTEGER,
        ZTYPE INTEGER);
"""

DEFAULT_LISTS = [
    {"id": LIST_ID, "name": "Groceries"},
    {"id": OTHER_LIST, "name": "Work"},
    {"id": DELETED_LIST, "name": "Old", "deleted": 1},
]
DEFAULT_ACCOUNTS = [
    {"id": ACCOUNT},
    {"id": INACTIVE_ACCOUNT, "inactive": 1},
    {"id": DELETED_ACCOUNT, "deleted": 1},
]


def apple(ts):
    return None if ts is None else to_apple_time(ts)


def make_reminders(path: Path, rems: list[dict], lists=DEFAULT_LISTS,
                   accounts=DEFAULT_ACCOUNTS, schema: str = SCHEMA) -> Path:
    """rems: {id, title?, title_doc?, notes?, notes_doc?, due?, all_day?, completed?,
    done?, created?, modified?, deleted?, flagged?, priority?, list?, parent?, ident?, tz?,
    account?} — times are Unix seconds."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(schema)
    for a in accounts:
        conn.execute("INSERT INTO ZREMCDOBJECT VALUES (?, 14, ?, ?, 2)",
                     (a["id"], a.get("deleted", 0), a.get("inactive", 0)))
    for lst in lists:
        conn.execute("INSERT INTO ZREMCDBASELIST VALUES (?, 3, ?, ?, NULL, 0, ?)",
                     (lst["id"], lst.get("name"), lst.get("deleted", 0), ACCOUNT))
    for r in rems:
        conn.execute(
            "INSERT INTO ZREMCDREMINDER VALUES "
            "(?, 39, 1, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (r["id"], r.get("title"), r.get("title_doc"), r.get("notes"), r.get("notes_doc"),
             apple(r.get("due")), r.get("all_day", 0), r.get("completed", 0),
             apple(r.get("done")), apple(r.get("created", NOW - 40 * DAY)),
             apple(r.get("modified", NOW - 2 * DAY)), r.get("deleted", 0),
             r.get("flagged", 0), r.get("priority", 0), r.get("list", LIST_ID),
             r.get("parent"), r.get("ident", uuid.uuid4().bytes),
             r.get("tz", "Asia/Kolkata"), r.get("account", ACCOUNT)),
        )
    conn.commit()
    conn.close()
    return path


def stores_dir(tmp_path: Path) -> Path:
    d = tmp_path / "Stores"
    d.mkdir(exist_ok=True)
    return d


def source(path: Path, days: int = 30, now: float = NOW) -> reminders.RemindersSource:
    return reminders.RemindersSource(config.SourceConfig(days=days), path=path, now=now)


def read(tmp_path: Path, rems: list[dict], **kw) -> list[sources.Item]:
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", rems, **{k: v for k, v in kw.items()
                                                  if k in ("lists", "accounts", "schema")})
    src = source(d, **{k: v for k, v in kw.items() if k in ("days", "now")})
    return src.read(None).items


def by_title(items) -> dict[str, sources.Item]:
    return {i.title: i for i in items}


# --- a single reminder ----------------------------------------------------------------------

def test_open_reminder_is_readable_and_self_contained(tmp_path):
    ident = uuid.UUID("12345678-1234-5678-1234-567812345678")
    due = calendar.timegm((2026, 9, 20, 9, 0, 0))              # 14:30 in UTC+05:30
    [item] = read(tmp_path, [{"id": 1, "title": "Buy milk", "due": due, "flagged": 1,
                              "priority": 1, "notes": "Oat milk, 2 litres", "ident": ident.bytes}])
    assert item.source == "reminders" and item.kind == "reminder"
    assert item.key == "Data-A:12345678-1234-5678-1234-567812345678"
    assert item.title == "Buy milk"
    assert item.text == ("Reminder: Buy milk\n"
                         "List: Groceries\n"
                         "Due: Sun 2026-09-20 14:30\n"
                         "Flagged: yes\n"
                         "Priority: high\n"
                         "Notes: Oat milk, 2 litres")
    assert item.ts == due
    assert item.meta == {"completed": False, "list": "Groceries", "due": due}


def test_minimal_open_reminder_has_no_optional_lines(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "Call the bank"}])
    assert item.text == "Reminder: Call the bank\nList: Groceries"
    assert item.meta == {"completed": False, "list": "Groceries", "due": None}


def test_triage_describes_open_and_completed(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Open one"},
        {"id": 2, "title": "Done one", "completed": 1, "done": NOW - DAY},
    ]))
    assert triage.describe(items["Open one"]) == "a reminder (to-do) the user wrote, open"
    assert triage.describe(items["Done one"]) == "a reminder (to-do) the user wrote, completed"


@pytest.mark.parametrize("value, label", [(0, None), (None, None), (1, "high"), (4, "high"),
                                          (5, "medium"), (6, "low"), (9, "low"), (10, None)])
def test_priority_levels(tmp_path, value, label):
    [item] = read(tmp_path, [{"id": 1, "title": "Task", "priority": value}])
    lines = [ln for ln in item.text.splitlines() if ln.startswith("Priority:")]
    assert lines == ([f"Priority: {label}"] if label else [])


def test_flagged_line_only_when_flagged(tmp_path):
    items = by_title(read(tmp_path, [{"id": 1, "title": "Flag", "flagged": 1},
                                     {"id": 2, "title": "Plain", "flagged": 0}]))
    assert "Flagged: yes" in items["Flag"].text
    assert "Flagged" not in items["Plain"].text


# --- due dates ------------------------------------------------------------------------------

def test_all_day_due_stored_at_utc_midnight_keeps_its_day(tmp_path):
    due = calendar.timegm((2026, 9, 25, 0, 0, 0))
    [item] = read(tmp_path, [{"id": 1, "title": "Pay rent", "due": due, "all_day": 1,
                              "tz": None}])
    assert "Due: Fri 2026-09-25 (all day)" in item.text
    assert item.meta["due"] == due


def test_all_day_due_stored_at_local_midnight_keeps_its_day(tmp_path):
    due = calendar.timegm((2026, 9, 24, 18, 30, 0))           # 2026-09-25 00:00 in UTC+05:30
    [item] = read(tmp_path, [{"id": 1, "title": "Pay rent", "due": due, "all_day": 1}])
    assert "Due: Fri 2026-09-25 (all day)" in item.text


def test_all_day_due_in_a_negative_offset_zone(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    due = calendar.timegm((2026, 9, 25, 0, 0, 0))
    [item] = read(tmp_path, [{"id": 1, "title": "Pay rent", "due": due, "all_day": 1}])
    assert "Due: Fri 2026-09-25 (all day)" in item.text


def test_floating_timed_due_is_wall_clock(tmp_path):
    due = calendar.timegm((2026, 9, 20, 9, 0, 0))
    [item] = read(tmp_path, [{"id": 1, "title": "Stretch", "due": due, "tz": None}])
    assert "Due: Sun 2026-09-20 09:00" in item.text


def test_absurd_due_dates_do_not_crash(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "Far away", "due": 1e14}])
    # A date that can't be real never becomes the item's time (it used to crash the run);
    # the last-modified time stands in.
    assert item.title == "Far away" and item.ts == pytest.approx(NOW - 2 * DAY)
    assert reminders.local_time("%Y", 1e20) == ""
    assert reminders.due_text(1e20, all_day=True, floating=False) == ""
    assert reminders.due_text(1e20, all_day=False, floating=True) == ""


def test_integer_due_dates_like_real_stores(tmp_path):
    due = calendar.timegm((2026, 9, 20, 9, 0, 0))
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", [{"id": 1, "title": "T"}])
    conn = sqlite3.connect(d / "Data-A.sqlite")
    conn.execute("UPDATE ZREMCDREMINDER SET ZDUEDATE = ?", (int(to_apple_time(due)),))
    conn.commit()
    conn.close()
    [item] = source(d).read(None).items
    assert item.meta["due"] == due and "Due: Sun 2026-09-20 14:30" in item.text


# --- which reminders are read ---------------------------------------------------------------

def test_completed_reminders_within_days_only(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Open", "completed": 0},
        {"id": 2, "title": "Recent", "completed": 1, "done": NOW - 3 * DAY},
        {"id": 3, "title": "Old", "completed": 1, "done": NOW - 31 * DAY, "modified": NOW},
        {"id": 4, "title": "Edge", "completed": 1, "done": NOW - 30 * DAY},
        {"id": 5, "title": "Just past edge", "completed": 1, "done": NOW - 30 * DAY - 1},
    ]))
    assert set(items) == {"Open", "Recent", "Edge"}
    recent = items["Recent"]
    assert recent.meta["completed"] is True
    assert recent.text.endswith("Completed: Tue 2026-09-15")


def test_days_setting_moves_the_completed_window(tmp_path):
    items = read(tmp_path, [{"id": 1, "title": "Done", "completed": 1, "done": NOW - 10 * DAY}],
                 days=7)
    assert items == []


def test_completed_without_a_completion_date_uses_last_modified(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Recent", "completed": 1, "modified": NOW - DAY},
        {"id": 2, "title": "Old", "completed": 1, "modified": NOW - 90 * DAY},
        {"id": 3, "title": "Unknown", "completed": 1, "modified": None},
    ]))
    assert set(items) == {"Recent"}
    assert "Completed: yes" in items["Recent"].text


def test_old_open_reminders_are_always_read(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "Ancient", "created": NOW - 3000 * DAY,
                              "modified": NOW - 2000 * DAY}])
    assert item.title == "Ancient"


def test_null_completed_counts_as_open(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "Open", "completed": None}])
    assert item.meta["completed"] is False


def test_deleted_and_hidden_reminders_are_skipped(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Visible"},
        {"id": 2, "title": "Marked deleted", "deleted": 1},
        {"id": 3, "title": "In deleted list", "list": DELETED_LIST},
        {"id": 4, "title": "No list", "list": None},
        {"id": 5, "title": "Dangling list", "list": 999},
        {"id": 6, "title": "Inactive account", "account": INACTIVE_ACCOUNT},
        {"id": 7, "title": "Deleted account", "account": DELETED_ACCOUNT},
        {"id": 8, "title": "Unknown account", "account": 999},
        {"id": 9, "title": "Deleted done", "deleted": 1, "completed": 1, "done": NOW},
    ]))
    assert set(items) == {"Visible", "Unknown account"}


def test_null_deletion_flags_count_as_not_deleted(tmp_path):
    lists = [{"id": LIST_ID, "name": "Groceries", "deleted": None}]
    [item] = read(tmp_path, [{"id": 1, "title": "Kept", "deleted": None}], lists=lists)
    assert item.title == "Kept"


# --- subtasks -------------------------------------------------------------------------------

def test_subtask_names_its_parent(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Plan trip"},
        {"id": 2, "title": "Book hotel", "parent": 1},
        {"id": 4, "title": None, "title_doc": title_doc("Pack bags"), "parent": 5},
        {"id": 5, "title": None, "title_doc": title_doc("Weekend")},
    ]))
    assert "Subtask of: Plan trip" in items["Book hotel"].text
    assert "Subtask of: Weekend" in items["Pack bags"].text
    assert "Subtask of" not in items["Plan trip"].text


def test_subtask_of_a_deleted_parent_is_skipped(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Gone", "deleted": 1},
        {"id": 2, "title": "Orphan", "parent": 1},
        {"id": 3, "title": "Missing parent", "parent": 999},
    ]))
    assert set(items) == {"Missing parent"}
    assert "Subtask of" not in items["Missing parent"].text


def test_subtask_of_a_completed_parent_still_names_it(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Long done", "completed": 1, "done": NOW - 400 * DAY},
        {"id": 2, "title": "Still open", "parent": 1},
    ]))
    assert set(items) == {"Still open"}
    assert "Subtask of: Long done" in items["Still open"].text


# --- titles and notes -----------------------------------------------------------------------

def test_null_title_is_decoded_from_the_title_document(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": None, "title_doc": title_doc("Renew passport"),
                              "notes": None, "notes_doc": title_doc("Bring two photos")}])
    assert item.title == "Renew passport"
    assert item.text.startswith("Reminder: Renew passport\n")
    assert item.text.endswith("Notes: Bring two photos")


def test_text_columns_win_over_documents(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "From column", "title_doc": title_doc("Doc"),
                              "notes": "Column notes", "notes_doc": title_doc("Doc notes")}])
    assert item.title == "From column" and "Notes: Column notes" in item.text


@pytest.mark.parametrize("blob", [b"garbage", b"\x1f\x8bnot gzip", gzip.compress(b"\xff\xff"),
                                  b""])
def test_undecodable_title_is_skipped_not_fatal(tmp_path, blob):
    items = by_title(read(tmp_path, [{"id": 1, "title": None, "title_doc": blob},
                                     {"id": 2, "title": "Fine"}]))
    assert set(items) == {"Fine"}


def test_blank_title_falls_back_to_the_first_line_of_notes(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "   ", "notes": "Water plants\nthe big ones"}])
    assert item.title == "Water plants"
    assert item.text.endswith("Notes: Water plants\nthe big ones")


def test_empty_reminder_is_skipped(tmp_path):
    assert read(tmp_path, [{"id": 1, "title": "", "notes": "  "}]) == []


def test_long_notes_and_titles_are_clipped(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "t" * 300, "notes": "n" * 20000}])
    assert len(item.title) == reminders.TITLE_CHARS
    assert len(item.text) < reminders.NOTES_CHARS + 500
    assert "[…truncated]" in item.text


def test_multiline_titles_become_one_line(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "Buy\n  eggs\tand flour"}])
    assert item.title == "Buy eggs and flour"
    assert item.text.startswith("Reminder: Buy eggs and flour\nList: ")


def test_unicode_survives(tmp_path):
    lists = [{"id": LIST_ID, "name": "किराना 🛒"}]
    [item] = read(tmp_path, [{"id": 1, "title": "Café ☕ — 牛乳を買う", "notes": "שלום 👋",
                              "title_doc": title_doc("ignored")}], lists=lists)
    assert item.title == "Café ☕ — 牛乳を買う"
    assert "List: किराना 🛒" in item.text and item.text.endswith("Notes: שלום 👋")
    assert item.meta["list"] == "किराना 🛒"


def test_unicode_title_document(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": None, "title_doc": title_doc("Ämter 📋 besuchen")}])
    assert item.title == "Ämter 📋 besuchen"


def test_unnamed_list_has_no_list_line(tmp_path):
    lists = [{"id": LIST_ID, "name": None}]
    [item] = read(tmp_path, [{"id": 1, "title": "T"}], lists=lists)
    assert "List:" not in item.text and item.meta["list"] == ""


# --- timestamps and keys --------------------------------------------------------------------

def test_ts_prefers_due_then_modified_then_created(tmp_path):
    items = by_title(read(tmp_path, [
        {"id": 1, "title": "Due", "due": NOW + 5 * DAY, "modified": NOW - DAY},
        {"id": 2, "title": "Modified", "modified": NOW - DAY, "created": NOW - 9 * DAY},
        {"id": 3, "title": "Created", "modified": None, "created": NOW - 9 * DAY},
        {"id": 4, "title": "Nothing", "modified": None, "created": None},
    ]))
    assert items["Due"].ts == NOW + 5 * DAY
    assert items["Modified"].ts == NOW - DAY
    assert items["Created"].ts == NOW - 9 * DAY
    assert items["Nothing"].ts == NOW


@pytest.mark.parametrize("ident, suffix", [
    (uuid.UUID("0f0e0d0c-0b0a-0908-0706-050403020100").bytes,
     "0F0E0D0C-0B0A-0908-0706-050403020100"),
    ("ABC-text-id", "ABC-text-id"),
    (b"\x01\x02", "0102"),
    (None, "7"),
    ("", "7"),
])
def test_key_forms(tmp_path, ident, suffix):
    [item] = read(tmp_path, [{"id": 7, "title": "T", "ident": ident}])
    assert item.key == f"Data-A:{suffix}"


def test_keys_and_hashes_are_stable_across_runs(tmp_path):
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", [
        {"id": 1, "title": "One", "due": NOW + DAY},
        {"id": 2, "title": "Two", "completed": 1, "done": NOW - DAY},
        {"id": 3, "title": "Three", "ident": None},
    ])
    first = source(d).read(None)
    second = source(d, now=NOW + 3600).read(first.cursor)
    assert first.cursor is None and second.cursor is None
    assert ([(i.key, i.content_hash) for i in first.items]
            == [(i.key, i.content_hash) for i in second.items])


def test_editing_a_reminder_changes_its_hash_not_its_key(tmp_path):
    d = stores_dir(tmp_path)
    db = make_reminders(d / "Data-A.sqlite", [{"id": 1, "title": "Draft"}])
    [before] = source(d).read(None).items
    conn = sqlite3.connect(db)
    conn.execute("UPDATE ZREMCDREMINDER SET ZTITLE = 'Final'")
    conn.commit()
    conn.close()
    [after] = source(d).read(None).items
    assert after.key == before.key and after.content_hash != before.content_hash


def test_open_reminders_come_first_and_the_cap_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(reminders, "MAX_REMINDERS", 2)
    items = read(tmp_path, [
        {"id": 1, "title": "Done", "completed": 1, "done": NOW - DAY, "modified": NOW},
        {"id": 2, "title": "Older open", "modified": NOW - 5 * DAY},
        {"id": 3, "title": "Newer open", "modified": NOW - DAY},
    ])
    assert [i.title for i in items] == ["Newer open", "Older open"]


# --- stores ---------------------------------------------------------------------------------

def test_every_store_is_read_and_other_files_ignored(tmp_path):
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-AAA.sqlite", [{"id": 1, "title": "From A"}])
    make_reminders(d / "Data-BBB.sqlite", [{"id": 1, "title": "From B"}])
    make_reminders(d / "Data-CCC.sqlite", [])                              # empty account
    make_reminders(d / "Other.sqlite", [{"id": 1, "title": "Not a store"}])
    (d / "Data-AAA.sqlite-wal").write_bytes(b"")
    (d / "Data-DIR.sqlite").mkdir()
    items = source(d).read(None).items
    assert sorted(i.title for i in items) == ["From A", "From B"]
    assert len({i.key for i in items}) == 2
    assert {i.key.split(":")[0] for i in items} == {"Data-AAA", "Data-BBB"}
    assert source(d).status() == sources.AVAILABLE


def test_same_row_in_two_stores_gets_two_keys(tmp_path):
    d = stores_dir(tmp_path)
    for name in ("Data-1.sqlite", "Data-2.sqlite"):
        make_reminders(d / name, [{"id": 1, "title": "Same", "ident": None}])
    assert sorted(i.key for i in source(d).read(None).items) == ["Data-1:1", "Data-2:1"]


def test_reads_a_wal_only_change(tmp_path):
    d = stores_dir(tmp_path)
    db = make_reminders(d / "Data-A.sqlite", [])
    live = sqlite3.connect(db)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("INSERT INTO ZREMCDREMINDER (Z_PK, ZTITLE, ZLIST, ZCOMPLETED, "
                 "ZMARKEDFORDELETION) VALUES (1, 'In WAL', ?, 0, 0)", (LIST_ID,))
    live.commit()
    try:
        [item] = source(d).read(None).items
        assert item.title == "In WAL"
    finally:
        live.close()


def test_default_path_is_under_home(hearth_home):
    src = reminders.RemindersSource(config.SourceConfig())
    assert src.path == hearth_home / reminders.STORES
    assert src.status() == sources.NOT_FOUND


def test_default_days_come_from_config():
    cfg = config.Config()
    assert reminders.RemindersSource(cfg.source("reminders")).days == 30


def test_missing_folder(tmp_path):
    src = source(tmp_path / "nope")
    assert src.status() == sources.NOT_FOUND
    with pytest.raises(sources.SourceUnavailable) as e:
        src.read(None)
    assert e.value.status == sources.NOT_FOUND


def test_folder_without_stores(tmp_path):
    d = stores_dir(tmp_path)
    (d / "notes.txt").write_text("x")
    assert source(d).status() == sources.NOT_FOUND
    with pytest.raises(sources.SourceUnavailable) as e:
        source(d).read(None)
    assert e.value.status == sources.NOT_FOUND


def test_path_that_is_a_file(tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    assert source(f).status() == sources.NOT_FOUND


def test_unlistable_folder_needs_full_disk_access(tmp_path):
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", [{"id": 1, "title": "T"}])
    d.chmod(0)
    try:
        assert source(d).status() == sources.NEEDS_FDA
        with pytest.raises(sources.SourceUnavailable) as e:
            source(d).read(None)
        assert e.value.status == sources.NEEDS_FDA
    finally:
        d.chmod(0o700)


def test_unreadable_store_needs_full_disk_access(tmp_path):
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", [{"id": 1, "title": "T"}])
    db = make_reminders(d / "Data-B.sqlite", [{"id": 1, "title": "T"}])
    db.chmod(0)
    try:
        assert source(d).status() == sources.NEEDS_FDA
        with pytest.raises(sources.SourceUnavailable) as e:
            source(d).read(None)
        assert e.value.status == sources.NEEDS_FDA
    finally:
        db.chmod(0o600)


def test_store_that_vanishes_after_listing_is_skipped(tmp_path, monkeypatch):
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", [{"id": 1, "title": "Kept"}])
    src = source(d)
    monkeypatch.setattr(src, "stores", lambda: [d / "Data-A.sqlite", d / "Data-Gone.sqlite"])
    assert [i.title for i in src.read(None).items] == ["Kept"]


def test_empty_store(tmp_path):
    assert read(tmp_path, []) == []


# --- unsupported databases ------------------------------------------------------------------

@pytest.mark.parametrize("schema", [
    "CREATE TABLE unrelated (x);",
    SCHEMA.replace("ZREMCDBASELIST", "ZOTHERLIST"),
    SCHEMA.replace("ZREMCDREMINDER", "ZOTHERREMINDER"),
])
def test_missing_tables_are_unsupported(tmp_path, schema):
    d = stores_dir(tmp_path)
    conn = sqlite3.connect(d / "Data-A.sqlite")
    conn.executescript(schema)
    conn.close()
    with pytest.raises(sources.SourceUnavailable) as e:
        source(d).read(None)
    assert e.value.status == "unsupported Reminders database"


@pytest.mark.parametrize("table, column", [
    ("ZREMCDREMINDER", "ZLIST"), ("ZREMCDREMINDER", "ZCOMPLETED"),
    ("ZREMCDREMINDER", "ZMARKEDFORDELETION"), ("ZREMCDBASELIST", "ZNAME"),
    ("ZREMCDBASELIST", "ZMARKEDFORDELETION"),
])
def test_missing_columns_are_unsupported(tmp_path, table, column):
    d = stores_dir(tmp_path)
    db = make_reminders(d / "Data-A.sqlite", [])
    conn = sqlite3.connect(db)
    conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.commit()
    conn.close()
    with pytest.raises(sources.SourceUnavailable) as e:
        source(d).read(None)
    assert e.value.status == "unsupported Reminders database"


def test_missing_both_title_columns_is_unsupported(tmp_path):
    d = stores_dir(tmp_path)
    db = make_reminders(d / "Data-A.sqlite", [])
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE ZREMCDREMINDER DROP COLUMN ZTITLE")
    conn.execute("ALTER TABLE ZREMCDREMINDER DROP COLUMN ZTITLEDOCUMENT")
    conn.commit()
    conn.close()
    with pytest.raises(sources.SourceUnavailable) as e:
        source(d).read(None)
    assert e.value.status == "unsupported Reminders database"


def test_one_bad_store_fails_the_read(tmp_path):
    d = stores_dir(tmp_path)
    make_reminders(d / "Data-A.sqlite", [{"id": 1, "title": "Fine"}])
    conn = sqlite3.connect(d / "Data-B.sqlite")
    conn.execute("CREATE TABLE unrelated (x)")
    conn.close()
    with pytest.raises(sources.SourceUnavailable):
        source(d).read(None)


def test_file_that_is_not_a_database_is_unsupported(tmp_path):
    d = stores_dir(tmp_path)
    (d / "Data-A.sqlite").write_bytes(b"this is not sqlite " * 100)
    with pytest.raises(sources.SourceUnavailable) as e:
        source(d).read(None)
    assert e.value.status == "unsupported Reminders database"
    assert "this is not" not in str(e.value)


MINIMAL = """
    CREATE TABLE ZREMCDREMINDER (Z_PK INTEGER PRIMARY KEY, ZTITLE VARCHAR, ZCOMPLETED INTEGER,
                                 ZMARKEDFORDELETION INTEGER, ZLIST INTEGER);
    CREATE TABLE ZREMCDBASELIST (Z_PK INTEGER PRIMARY KEY, ZNAME VARCHAR,
                                 ZMARKEDFORDELETION INTEGER);
"""


def test_older_schema_with_only_the_required_columns(tmp_path):
    d = stores_dir(tmp_path)
    conn = sqlite3.connect(d / "Data-A.sqlite")
    conn.executescript(MINIMAL)
    conn.executescript(f"""
        INSERT INTO ZREMCDBASELIST VALUES ({LIST_ID}, 'Inbox', 0);
        INSERT INTO ZREMCDREMINDER VALUES (1, 'Open', 0, 0, {LIST_ID});
        INSERT INTO ZREMCDREMINDER VALUES (2, 'Done, date unknown', 1, 0, {LIST_ID});
        INSERT INTO ZREMCDREMINDER VALUES (3, 'Deleted', 0, 1, {LIST_ID});
    """)
    conn.close()
    [item] = source(d).read(None).items
    assert item.title == "Open" and item.key == "Data-A:1" and item.ts == NOW
    assert item.text == "Reminder: Open\nList: Inbox"


def test_title_document_only_schema(tmp_path):
    d = stores_dir(tmp_path)
    conn = sqlite3.connect(d / "Data-A.sqlite")
    conn.executescript(MINIMAL.replace("ZTITLE VARCHAR", "ZTITLEDOCUMENT BLOB"))
    conn.execute(f"INSERT INTO ZREMCDBASELIST VALUES ({LIST_ID}, 'Inbox', 0)")
    conn.execute("INSERT INTO ZREMCDREMINDER VALUES (1, ?, 0, 0, ?)",
                 (title_doc("From doc"), LIST_ID))
    conn.commit()
    conn.close()
    [item] = source(d).read(None).items
    assert item.title == "From doc"


def test_registry_style_construction_reads_nothing_real(hearth_home):
    """Built like the registry builds it: the path lives under the test's fake home."""
    src = reminders.RemindersSource(config.Config().source("reminders"))
    assert str(src.path).startswith(str(hearth_home))


# --- review fixes ---------------------------------------------------------------------------

def test_one_malformed_row_does_not_hide_the_others(tmp_path):
    d = stores_dir(tmp_path)
    db = make_reminders(d / "Data-A.sqlite", [
        {"id": 1, "title": "Pay rent", "due": NOW + DAY},
        {"id": 2, "title": "Broken", "due": NOW + 2 * DAY},
    ])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE ZREMCDREMINDER SET ZDUEDATE = 1e300 WHERE Z_PK = 2")     # overflows
    conn.execute("UPDATE ZREMCDREMINDER SET ZNOTES = CAST('note ' || X'FF' AS TEXT) "
                 "WHERE Z_PK = 1")                                              # bad UTF-8
    conn.commit()
    conn.close()
    items = by_title(source(d).read(None).items)
    assert "Pay rent" in items
    assert "�" in items["Pay rent"].text


def test_huge_title_keeps_due_and_list_lines(tmp_path):
    [item] = read(tmp_path, [{"id": 1, "title": "x" * 9000, "due": NOW + DAY}])
    lines = item.text.split("\n")
    assert len(lines[0]) <= reminders.LINE_CHARS + len("Reminder: ")
    assert any(line.startswith("Due: ") for line in lines)
    assert any(line.startswith("List: ") for line in lines)
