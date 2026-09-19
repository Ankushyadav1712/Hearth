"""Calendar source, against synthetic Calendar.sqlitedb files that mirror the real columns."""

import calendar as cal
import sqlite3
import time
from pathlib import Path

import pytest

from hearth import config, sources
from hearth.sources import calendar
from hearth.sources.base import APPLE_EPOCH, to_apple_time

DAY = 86400


@pytest.fixture(autouse=True)
def new_york(monkeypatch):
    """A zone with daylight saving, so floating-time conversion is really exercised."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def local(y, m, d, hh=0, mm=0, ss=0) -> float:
    """Unix time of a wall-clock time in the local (test) zone."""
    return time.mktime((y, m, d, hh, mm, ss, 0, 0, -1))


def apple(unix: float) -> float:
    return to_apple_time(unix)


def floating(y, m, d, hh=0, mm=0, ss=0) -> float:
    """How Calendar stores a floating (all-day) time: the wall clock read as if it were UTC."""
    return cal.timegm((y, m, d, hh, mm, ss)) - APPLE_EPOCH


@pytest.fixture
def now():
    return local(2026, 9, 18, 12, 0)


# --- synthetic database ---------------------------------------------------------------------

SCHEMA = """
    CREATE TABLE Store (ROWID INTEGER PRIMARY KEY, name TEXT, type INTEGER, disabled INTEGER);
    CREATE TABLE Calendar (ROWID INTEGER PRIMARY KEY, title TEXT, type INTEGER, flags INTEGER,
        UUID TEXT, store_id INTEGER, self_identity_email TEXT, owner_identity_email TEXT,
        subcal_url TEXT);
    CREATE TABLE CalendarItem (ROWID INTEGER PRIMARY KEY, summary TEXT, location_id INTEGER,
        description TEXT, start_date REAL, start_tz TEXT, end_date REAL, end_tz TEXT,
        all_day INTEGER, calendar_id INTEGER, orig_item_id INTEGER, orig_date REAL,
        organizer_id INTEGER, status INTEGER, invitation_status INTEGER, availability INTEGER,
        privacy_level INTEGER, url TEXT, last_modified REAL, has_recurrences INTEGER,
        has_attendees INTEGER, hidden INTEGER, entity_type INTEGER, unique_identifier TEXT,
        UUID TEXT, conference_url TEXT, due_date REAL, completion_date REAL,
        creation_date REAL, phantom_master INTEGER, junk_status INTEGER);
    CREATE TABLE Location (ROWID INTEGER PRIMARY KEY, title TEXT, address TEXT,
        latitude REAL, longitude REAL, item_owner_id INTEGER);
    CREATE TABLE Participant (ROWID INTEGER PRIMARY KEY, UUID TEXT, owner_id INTEGER,
        identity_id INTEGER, email TEXT, role INTEGER, status INTEGER, is_self INTEGER,
        entity_type INTEGER);
    CREATE TABLE Identity (display_name TEXT, address TEXT, first_name TEXT, last_name TEXT);
    CREATE TABLE Recurrence (ROWID INTEGER PRIMARY KEY, owner_id INTEGER, frequency INTEGER,
        interval INTEGER, end_date REAL, count INTEGER, specifier TEXT);
    CREATE TABLE OccurrenceCache (day REAL, event_id INTEGER, calendar_id INTEGER,
        store_id INTEGER, occurrence_date REAL, occurrence_start_date REAL,
        occurrence_end_date REAL, latest_possible_alarm REAL, earliest_possible_alarm REAL,
        next_reminder_date REAL);
"""


def make_calendar(path: Path, events=(), *, cache=(), people=(), identities=(), locations=(),
                  recurrences=(), calendars=None, stores=None) -> Path:
    """events: {id, summary, notes, start, end (Apple seconds), tz, all_day, calendar, uid, ...};
    cache: {event, date, start?, end, reminder?} (Apple seconds, already local like the real
    cache); people: {id, owner, kind (7/8), email, identity, is_self}."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for s in [{"id": 1}, {"id": 2, "disabled": 1}] if stores is None else stores:
        conn.execute("INSERT INTO Store (ROWID, name, type, disabled) VALUES (?,?,?,?)",
                     (s["id"], "Account", s.get("type", 2), s.get("disabled", 0)))
    default = [{"id": 1, "title": "Work"}, {"id": 2, "title": "Old", "store": 2}]
    for c in default if calendars is None else calendars:
        conn.execute(
            "INSERT INTO Calendar (ROWID, title, type, flags, UUID, store_id, "
            "self_identity_email, subcal_url) VALUES (?,?,?,?,?,?,?,?)",
            (c["id"], c.get("title"), None, 0, f"cal-{c['id']}", c.get("store", 1),
             c.get("self_email", "mailto:me@example.com"), c.get("subcal_url")))
    for e in events:
        conn.execute(
            "INSERT INTO CalendarItem (ROWID, summary, location_id, description, start_date, "
            "start_tz, end_date, end_tz, all_day, calendar_id, orig_item_id, orig_date, "
            "organizer_id, status, invitation_status, availability, privacy_level, url, "
            "has_recurrences, has_attendees, hidden, entity_type, unique_identifier, UUID, "
            "conference_url, phantom_master, junk_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (e["id"], e.get("summary", "Event"), e.get("location"), e.get("notes"),
             e.get("start"), e.get("tz", "America/New_York"), e.get("end", e.get("start")),
             e.get("tz", "America/New_York"), e.get("all_day", 0), e.get("calendar", 1),
             e.get("orig", 0), e.get("orig_date"), e.get("organizer"), e.get("status", 0), 0,
             0, 0, e.get("url"), e.get("recurring", 0), int(bool(people)), e.get("hidden", 0),
             e.get("entity_type", 2), e.get("uid", f"uid-{e['id']}"), f"UUID-{e['id']}",
             e.get("conference_url"), e.get("phantom"), 0))
    for o in cache:
        conn.execute(
            "INSERT INTO OccurrenceCache (day, event_id, calendar_id, store_id, occurrence_date, "
            "occurrence_start_date, occurrence_end_date, next_reminder_date) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (o["date"], o["event"], 1, 1, o["date"], o.get("start"), o.get("end", o["date"]),
             o.get("reminder")))
    for i in identities:
        conn.execute("INSERT INTO Identity (rowid, display_name, address) VALUES (?,?,?)",
                     (i["id"], i.get("name"), i.get("address")))
    for p in people:
        conn.execute(
            "INSERT INTO Participant (ROWID, UUID, owner_id, identity_id, email, role, status, "
            "is_self, entity_type) VALUES (?,?,?,?,?,?,?,?,?)",
            (p["id"], f"P-{p['id']}", p["owner"], p.get("identity"), p.get("email"), 0, 0,
             p.get("is_self", 0), p.get("kind", 7)))
    for loc in locations:
        conn.execute("INSERT INTO Location (ROWID, title, address) VALUES (?,?,?)",
                     (loc["id"], loc.get("title"), loc.get("address")))
    for r in recurrences:
        conn.execute("INSERT INTO Recurrence (owner_id, frequency, interval) VALUES (?,?,?)",
                     (r["owner"], r["frequency"], r.get("interval", 1)))
    conn.commit()
    conn.close()
    return path


def timed(event_id, start, minutes=60, **kw) -> dict:
    return {"id": event_id, "start": apple(start), "end": apple(start + minutes * 60), **kw}


def occurrence(event_id, start, minutes=60, **kw) -> dict:
    return {"event": event_id, "date": apple(start), "end": apple(start + minutes * 60), **kw}


def read(db, now, days=30, days_ahead=60, include_subscribed=False):
    cfg = config.SourceConfig(days=days, days_ahead=days_ahead,
                              include_subscribed=include_subscribed)
    return calendar.CalendarSource(cfg, path=db, now=now).read(None).items


def by_key(items):
    return {i.key: i for i in items}


# --- a single event -------------------------------------------------------------------------

def test_single_event_with_every_detail(tmp_path, now):
    start = local(2026, 9, 22, 14, 0)
    db = make_calendar(
        tmp_path / "Calendar.sqlitedb",
        [timed(1, start, 90, summary="Design review", notes="Bring the Q3 numbers.",
               uid="E1", url="https://example.com/doc",
               conference_url="https://meet.example.com/abc", location=5, organizer=10)],
        cache=[occurrence(1, start, 90)],
        locations=[{"id": 5, "title": "Blue Room", "address": "1 Main St\nSpringfield"}],
        identities=[{"id": 1, "name": "Alice Smith", "address": "mailto:alice@example.com"}],
        people=[
            {"id": 11, "owner": 1, "email": "bob@example.com"},                   # attendee
            {"id": 10, "owner": 1, "kind": 8, "identity": 1, "email": "alice@example.com"},
            {"id": 12, "owner": 1, "email": "me2@example.com", "is_self": 1},    # the user
            {"id": 13, "owner": 1, "email": "ME@example.com"},       # calendar's own address
            {"id": 14, "owner": 1, "identity": 1, "email": "alice@example.com"},  # duplicate
            {"id": 15, "owner": 2, "email": "other@example.com"},    # someone else's event
        ],
    )
    [item] = read(db, now)
    assert item.source == "calendar" and item.kind == "event"
    assert item.key == "E1"
    assert item.title == "Design review"
    assert item.ts == start
    assert item.meta == {"when": "upcoming", "calendar": "Work"}
    assert item.text == (
        "When: Tue 22 Sep 2026, 14:00–15:30\nStatus: upcoming\n"
        "Calendar: Work\n"
        "Where: Blue Room, 1 Main St, Springfield\n"
        "With: Alice Smith (organizer), bob@example.com\n"
        "Link: https://example.com/doc\n"
        "Link: https://meet.example.com/abc\n"
        "Notes: Bring the Q3 numbers."
    )


def test_past_event_and_the_same_link_twice(tmp_path, now):
    start = local(2026, 9, 1, 9, 0)
    db = make_calendar(tmp_path / "c.db", [timed(1, start, 30, url=" https://x.test ",
                                                  conference_url="https://x.test")])
    [item] = read(db, now)
    assert item.meta["when"] == "past"
    assert item.text == ("When: Tue 01 Sep 2026, 09:00–09:30\nStatus: already happened\nCalendar: Work\n"
                         "Link: https://x.test")


def test_event_in_progress_is_upcoming(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [timed(1, now - 1800, 60)])
    [item] = read(db, now)
    assert item.meta["when"] == "upcoming" and item.ts == now - 1800


def test_where_drops_a_title_repeated_in_the_address(tmp_path, now):
    db = make_calendar(
        tmp_path / "c.db",
        [timed(1, now + DAY, location=1), timed(2, now + DAY, location=2),
         timed(3, now + DAY, location=3)],
        locations=[{"id": 1, "title": "Cafe Rio", "address": "Cafe Rio, 2 High St"},
                   {"id": 2, "title": "", "address": "2 High St"},
                   {"id": 3, "title": "Home"}])
    wheres = {i.key: [l for l in i.text.splitlines() if l.startswith("Where:")]
              for i in read(db, now)}
    assert wheres == {"uid-1": ["Where: Cafe Rio, 2 High St"], "uid-2": ["Where: 2 High St"],
                      "uid-3": ["Where: Home"]}


# --- times ----------------------------------------------------------------------------------

def test_all_day_and_floating_events_use_local_dates(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        # All-day, stored as floating midnight-to-23:59:59, not in the cache: fallback.
        {"id": 1, "start": floating(2026, 9, 20), "end": floating(2026, 9, 20, 23, 59, 59),
         "all_day": 1, "tz": "_float"},
        # Multi-day, across the end of daylight saving time (1 Nov 2026 in New York).
        {"id": 2, "start": floating(2026, 10, 30), "end": floating(2026, 11, 1, 23, 59, 59),
         "all_day": 1, "tz": "_float"},
        # An exclusive end (next midnight) is still one day.
        {"id": 3, "start": floating(2026, 9, 25), "end": floating(2026, 9, 26), "all_day": 1,
         "tz": "_float"},
        # A floating timed event happens at that wall-clock time here.
        {"id": 4, "start": floating(2026, 9, 24, 9), "end": floating(2026, 9, 24, 10),
         "tz": "_float"},
        # No zone at all on an all-day event: floating too.
        {"id": 5, "start": floating(2026, 9, 27), "end": floating(2026, 9, 27, 23, 59, 59),
         "all_day": 1, "tz": None},
        # From the cache, which stores all-day occurrences as local midnight already.
        {"id": 6, "start": floating(2026, 9, 10), "end": floating(2026, 9, 10, 23, 59, 59),
         "all_day": 1, "tz": "_float"},
    ], cache=[{"event": 6, "date": apple(local(2026, 9, 10)),
               "end": apple(local(2026, 9, 10)) + DAY - 1}])
    items = by_key(read(db, now))
    expect = {
        "uid-1": (local(2026, 9, 20), "Sun 20 Sep 2026 (all day)", "upcoming"),
        "uid-2": (local(2026, 10, 30), "Fri 30 Oct 2026 – Sun 01 Nov 2026 (all day)",
                  "upcoming"),
        "uid-3": (local(2026, 9, 25), "Fri 25 Sep 2026 (all day)", "upcoming"),
        "uid-4": (local(2026, 9, 24, 9), "Thu 24 Sep 2026, 09:00–10:00", "upcoming"),
        "uid-5": (local(2026, 9, 27), "Sun 27 Sep 2026 (all day)", "upcoming"),
        "uid-6": (local(2026, 9, 10), "Thu 10 Sep 2026 (all day)", "past"),
    }
    assert set(items) == set(expect)
    for key, (ts, shown, state) in expect.items():
        assert items[key].ts == ts, key
        assert items[key].text.splitlines()[0] == f"When: {shown}", key
        assert items[key].meta["when"] == state, key


def test_all_day_event_today_is_upcoming(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        {"id": 1, "start": floating(2026, 9, 18), "end": floating(2026, 9, 18, 23, 59, 59),
         "all_day": 1, "tz": "_float"}])
    [item] = read(db, now)
    assert item.meta["when"] == "upcoming"


def test_when_formats():
    o = calendar.Occurrence
    at = local(2026, 9, 19, 23, 0)
    assert calendar.when(o(at, at, False)) == "Sat 19 Sep 2026, 23:00"
    assert (calendar.when(o(at, at + 7200, False))
            == "Sat 19 Sep 2026, 23:00 – Sun 20 Sep 2026, 01:00")
    assert calendar.when(o(at, at - 60, False)) == "Sat 19 Sep 2026, 23:00"
    midnight = local(2026, 9, 19)
    assert calendar.when(o(midnight, midnight, True)) == "Sat 19 Sep 2026 (all day)"
    assert calendar.when(o(midnight, midnight + DAY, True)) == "Sat 19 Sep 2026 (all day)"
    assert (calendar.when(o(midnight, midnight + 2 * DAY, True))
            == "Sat 19 Sep 2026 – Sun 20 Sep 2026 (all day)")


# --- the window -----------------------------------------------------------------------------

def test_window_boundaries_without_cache(tmp_path, now):
    lo, hi = now - DAY, now + DAY
    db = make_calendar(tmp_path / "c.db", [
        {"id": 1, "start": apple(lo - 3600), "end": apple(lo)},          # ends at lo: in
        {"id": 2, "start": apple(lo - 3600), "end": apple(lo - 1)},      # ends before: out
        {"id": 3, "start": apple(hi), "end": apple(hi + 3600)},          # starts at hi: in
        {"id": 4, "start": apple(hi + 1), "end": apple(hi + 3600)},      # after: out
        {"id": 5, "start": apple(lo - 5 * DAY), "end": apple(hi + 5 * DAY)},  # spans it: in
    ])
    assert {i.key for i in read(db, now, days=1, days_ahead=1)} == {"uid-1", "uid-3", "uid-5"}


def test_window_boundaries_with_cache(tmp_path, now):
    lo, hi = now - DAY, now + DAY
    far = apple(now - 400 * DAY)       # the items' own dates are irrelevant once cached
    events = [{"id": n, "start": far, "end": far, "recurring": 1} for n in range(1, 6)]
    db = make_calendar(tmp_path / "c.db", events, cache=[
        {"event": 1, "date": apple(lo - 3600), "end": apple(lo)},
        {"event": 2, "date": apple(lo - 3600), "end": apple(lo - 1)},
        {"event": 3, "date": apple(hi), "end": apple(hi + 3600)},
        {"event": 4, "date": apple(hi + 1), "end": apple(hi + 3600)},
        {"event": 5, "date": apple(lo - 5 * DAY), "end": apple(hi + 5 * DAY)},
    ])
    assert {i.key for i in read(db, now, days=1, days_ahead=1)} == {"uid-1", "uid-3", "uid-5"}


def test_zero_or_negative_days_mean_just_now(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [timed(1, now - 600, 20), timed(2, now + 600),
                                           timed(3, now - 7200, 20)])
    assert [i.key for i in read(db, now, days=0, days_ahead=0)] == ["uid-1"]
    assert [i.key for i in read(db, now, days=-5, days_ahead=-5)] == ["uid-1"]


def test_cache_decides_for_events_it_knows(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        # A series that started long ago: in the window only through the cache.
        timed(1, local(2024, 1, 3, 9), recurring=1),
        # Its own date is in the window, but the cache puts its occurrence elsewhere.
        timed(2, now + DAY),
        # Not in the cache at all: its own dates are used.
        timed(3, now + 2 * DAY),
        # Only a to-do occurrence in the cache: that row isn't an event occurrence.
        timed(4, now - 300 * DAY),
        timed(5, now + 3 * DAY),
    ], cache=[
        occurrence(1, local(2026, 9, 23, 9)),
        occurrence(2, now + 200 * DAY),
        occurrence(4, now + DAY, reminder=apple(now + DAY)),
        occurrence(5, now + 3 * DAY, reminder=apple(now + 3 * DAY)),
    ])
    items = by_key(read(db, now))
    assert set(items) == {"uid-1", "uid-3", "uid-5"}
    assert items["uid-1"].ts == local(2026, 9, 23, 9)


def test_cache_rows_of_one_occurrence_merge_and_moved_start_wins(tmp_path, now):
    date = apple(now + DAY)
    db = make_calendar(tmp_path / "c.db", [timed(1, now + DAY), timed(2, now + 2 * DAY)],
                       cache=[
                           {"event": 1, "date": date, "start": None, "end": date + 3600},
                           {"event": 1, "date": date, "start": date + 1800,
                            "end": date + 7200},
                           {"event": 2, "date": apple(now + 2 * DAY),
                            "start": apple(now + 2 * DAY + 5400),
                            "end": apple(now + 2 * DAY + 9000)},
                       ])
    items = by_key(read(db, now))
    assert items["uid-1"].text.startswith("When: Sat 19 Sep 2026, 12:00–14:00\nStatus: upcoming\n")
    assert "Repeats" not in items["uid-1"].text
    assert items["uid-2"].ts == now + 2 * DAY + 5400


# --- recurring series -----------------------------------------------------------------------

def test_daily_series_is_one_item(tmp_path, now):
    days = [local(2026, 8, d, 9) for d in range(1, 32)] + \
           [local(2026, m, d, 9) for m in (9, 11) for d in range(1, 31)] + \
           [local(2026, 10, d, 9) for d in range(1, 32)]
    db = make_calendar(tmp_path / "c.db",
                       [timed(1, local(2026, 1, 5, 9), 30, summary="Stand-up", uid="S1",
                              recurring=1)],
                       cache=[occurrence(1, d, 30) for d in days],
                       recurrences=[{"owner": 1, "frequency": 1}])
    [item] = read(db, now)
    assert item.key == "S1" and item.title == "Stand-up"
    assert item.ts == local(2026, 9, 19, 9)          # today's 09:00 is over; next is tomorrow
    assert item.meta == {"when": "upcoming", "calendar": "Work"}
    # The pattern, not the next dates, so the text (and its hash) doesn't change every day.
    assert item.text.splitlines()[0] == "Repeats: daily, 09:00–09:30"
    later = read(db, now + 3 * DAY)[0]
    assert later.content_hash == item.content_hash and later.ts == local(2026, 9, 22, 9)


def test_series_in_the_past_and_intervals(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        timed(1, local(2026, 1, 5, 10), recurring=1, uid="F"),
        timed(2, local(2026, 1, 5, 10), recurring=1, uid="Odd"),
        timed(3, local(2026, 1, 5, 10), recurring=1, uid="NoRule"),
    ], cache=[
        occurrence(1, local(2026, 8, 24, 10)), occurrence(1, local(2026, 9, 7, 10)),
        occurrence(2, local(2026, 9, 28, 10)),
        occurrence(3, local(2026, 9, 28, 10)),
    ], recurrences=[{"owner": 1, "frequency": 2, "interval": 2},
                    {"owner": 2, "frequency": 9}])
    items = by_key(read(db, now))
    f = items["F"]
    assert f.meta["when"] == "past" and f.ts == local(2026, 9, 7, 10)
    assert f.text.splitlines()[0] == "Repeats: every 2 weeks on Mon, 10:00–11:00"
    assert items["Odd"].text.splitlines()[0] == "Repeats: on Mon, 10:00–11:00"
    assert items["NoRule"].text.splitlines()[0] == "Repeats: on Mon, 10:00–11:00"


@pytest.mark.parametrize("frequency, interval, text", [
    (1, 1, "daily"), (2, 1, "weekly"), (3, 1, "monthly"), (4, 1, "yearly"), (2, 3, "every 3 weeks"),
    (3, None, "monthly"), (4, 0, "yearly"), (0, 1, ""), (None, None, ""),
])
def test_rule_text(frequency, interval, text):
    assert calendar.rule_text(frequency, interval) == text


def test_moved_occurrence_joins_its_series(tmp_path, now):
    moved_from = local(2026, 10, 5, 10)
    db = make_calendar(tmp_path / "c.db", [
        timed(1, local(2026, 1, 5, 10), summary="Weekly sync", uid="M", recurring=1),
        timed(2, local(2026, 10, 6, 15), summary="Weekly sync (moved)", uid="M", orig=1,
              orig_date=apple(moved_from)),
    ], cache=[occurrence(1, local(2026, 9, 21, 10)), occurrence(1, local(2026, 9, 28, 10)),
              occurrence(2, local(2026, 10, 6, 15))],
       recurrences=[{"owner": 1, "frequency": 2}])
    [item] = read(db, now)
    assert item.key == "M" and item.title == "Weekly sync"
    assert item.text.splitlines()[0] == "Repeats: weekly on Mon, Tue, 10:00–11:00"


def test_series_found_only_through_a_moved_occurrence(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        timed(1, local(2025, 1, 6, 10), summary="Old series", uid="M", recurring=1),
        timed(2, local(2026, 9, 30, 15), uid="M", orig=1, orig_date=apple(local(2026, 9, 28))),
    ], cache=[occurrence(1, local(2025, 1, 6, 10)), occurrence(2, local(2026, 9, 30, 15))])
    [item] = read(db, now)
    assert item.key == "M" and item.title == "Old series"
    assert item.ts == local(2026, 9, 30, 15)


def test_moved_occurrence_of_a_hidden_series_stands_alone(tmp_path, now):
    moved_from = local(2026, 10, 5, 10)
    db = make_calendar(tmp_path / "c.db", [
        timed(1, local(2026, 1, 5, 10), uid="M", recurring=1, hidden=1),
        timed(2, local(2026, 10, 6, 15), summary="Moved", uid="M", orig=1,
              orig_date=apple(moved_from)),
        timed(3, local(2026, 10, 7, 15), summary="Phantom's child", uid="P", orig=4),
        timed(4, local(2026, 10, 7, 15), uid="P", recurring=1, phantom=1),
    ], cache=[occurrence(1, local(2026, 9, 21, 10)), occurrence(2, local(2026, 10, 6, 15))])
    items = by_key(read(db, now))
    assert set(items) == {f"M:{int(apple(moved_from))}", "P:3"}
    assert items[f"M:{int(apple(moved_from))}"].title == "Moved"
    assert "Repeats" not in items["P:3"].text


# --- what is skipped ------------------------------------------------------------------------

def test_skips_hidden_cancelled_tasks_empty_disabled_and_placeholders(tmp_path, now):
    at = now + DAY
    db = make_calendar(tmp_path / "c.db", [
        timed(1, at, hidden=1),
        timed(2, at, status=3),                              # cancelled
        timed(3, at, entity_type=3),                         # a to-do
        timed(4, at, summary="", notes=None),
        timed(5, at, summary="   ", notes=" \n "),
        timed(6, at, calendar=2),                            # its account is turned off
        timed(7, at, phantom=1),
        timed(8, at, summary=None, notes="Call the plumber"),
        timed(9, at, status=2),                              # tentative: kept
        timed(10, at, calendar=99),                          # unknown calendar: kept
    ])
    items = by_key(read(db, now))
    assert set(items) == {"uid-8", "uid-9", "uid-10"}
    assert items["uid-8"].title == "Untitled event"
    assert items["uid-8"].text.endswith("Notes: Call the plumber")
    assert items["uid-10"].meta["calendar"] == ""
    assert "Calendar:" not in items["uid-10"].text


def test_subscribed_calendars_are_skipped_unless_asked_for(tmp_path, now):
    """Holidays and sports fixtures come from calendars someone else publishes: skipped by
    default. Both markers count: a subscription URL (a subscription kept in iCloud) and the
    account that holds subscriptions (one kept on the Mac)."""
    at = now + DAY
    db = make_calendar(
        tmp_path / "c.db",
        [timed(1, at, summary="Dentist"), timed(2, at, summary="Diwali", calendar=2),
         timed(3, at, summary="Match day", calendar=3), timed(4, at, summary="Standup",
                                                               calendar=99)],
        stores=[{"id": 1}, {"id": 2, "type": calendar.SUBSCRIBED_STORE}],
        calendars=[{"id": 1, "title": "Home"},
                   {"id": 2, "title": "Holidays in India", "store": 2,
                    "subcal_url": "webcal://example.com/holidays.ics"},
                   {"id": 3, "title": "Fixtures", "subcal_url": "https://example.com/f.ics"}])
    assert {i.title for i in read(db, now)} == {"Dentist", "Standup"}
    assert {i.title for i in read(db, now, include_subscribed=True)} == \
        {"Dentist", "Diwali", "Match day", "Standup"}


def test_subscription_markers_are_optional_columns(tmp_path, now):
    """A database without subcal_url or Store.type (older macOS) still reads everything."""
    db = make_calendar(tmp_path / "c.db", [timed(1, now + DAY, summary="Dentist")])
    conn = sqlite3.connect(db)
    conn.executescript("ALTER TABLE Calendar DROP COLUMN subcal_url;"
                       "ALTER TABLE Store DROP COLUMN type;")
    conn.commit()
    conn.close()
    assert [i.title for i in read(db, now)] == ["Dentist"]


def test_subscribed_setting_defaults_to_off_and_is_in_the_default_config():
    assert config.SourceConfig().include_subscribed is False
    assert "include_subscribed = false" in config.DEFAULT_CONFIG
    assert config.Config().source("calendar").include_subscribed is False


HOLIDAYS = [{"id": 1, "title": "Home"},
            {"id": 2, "title": "Holidays", "store": 1, "subcal_url": "webcal://example.com/h.ics"}]


def gone(db, now, include_subscribed=False):
    cfg = config.SourceConfig(days=30, days_ahead=60, include_subscribed=include_subscribed)
    return calendar.CalendarSource(cfg, path=db, now=now).read(None).gone


def test_gone_means_cancelled_or_in_a_skipped_calendar_at_any_date(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        timed(1, now + DAY, summary="Dentist"),
        timed(2, now - 400 * DAY, summary="Cancelled long ago", status=3),
        timed(3, now + DAY, summary="Cancelled soon", status=3),
        timed(4, now - 400 * DAY, summary="Old holiday", calendar=2),
        timed(5, now + DAY, summary="Holiday", calendar=2),
        timed(6, now + 2 * DAY, summary="Moved one", orig=1, orig_date=now, status=3),
    ], calendars=HOLIDAYS, stores=[{"id": 1}])
    assert gone(db, now) == ["uid-2", "uid-3", "uid-4", "uid-5"]
    assert gone(db, now, include_subscribed=True) == ["uid-2", "uid-3"]


def test_a_uid_shared_with_a_live_event_is_not_gone(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        timed(1, now + DAY, summary="Planning", uid="same"),
        timed(2, now + DAY, summary="Planning (holiday copy)", uid="same", calendar=2),
    ], calendars=HOLIDAYS, stores=[{"id": 1}])
    items = read(db, now)
    assert [i.key for i in items] == ["same"]
    assert gone(db, now) == ["same#2"]


def test_a_cancelled_occurrence_shown_on_its_own_is_gone(tmp_path, now):
    """An invitation to one occurrence of someone else's series (its master is a placeholder),
    or a moved occurrence of a hidden series, is its own item; cancelling it makes it gone."""
    moved_from, invited_for = local(2026, 10, 5, 10), local(2026, 10, 7, 15)
    rows = [
        timed(1, local(2026, 1, 5, 10), uid="M", recurring=1, hidden=1),
        timed(2, local(2026, 10, 6, 15), summary="Moved", uid="M", orig=1,
              orig_date=apple(moved_from), status=3),
        timed(3, invited_for, summary="Invited once", uid="P", orig=4,
              orig_date=apple(invited_for), status=3),
        timed(4, invited_for, uid="P", recurring=1, phantom=1),
        timed(5, now + DAY, summary="Series", uid="S", recurring=1),
        timed(6, now + 2 * DAY, summary="One moved", uid="S", orig=5, orig_date=apple(now),
              status=3),                                 # its series is still read: not gone
    ]
    db = make_calendar(tmp_path / "c.db", rows)
    assert gone(db, now) == sorted([f"M:{int(apple(moved_from))}",
                                    f"P:{int(apple(invited_for))}"])


def test_events_without_a_uid_are_never_reported_gone(tmp_path, now):
    """Their key is the row number, which a resync can hand to another event."""
    db = make_calendar(tmp_path / "c.db", [timed(1, now + DAY, uid="", status=3)])
    assert gone(db, now) == []


def test_a_shared_uid_is_remembered_so_a_missing_live_copy_is_never_forgotten(tmp_path, now):
    """The reviewer's case: the user's event and a subscribed copy share a UID. One night the
    user's account is resyncing and its copy is missing: the subscribed copy would then take
    over the bare key and the live event would be removed. The shared UID is remembered."""
    from hearth.store import Store
    from test_triage import FakeModel, keep
    live = timed(1, now - 25 * DAY, summary="Planning", uid="same")
    copy = timed(2, now - 25 * DAY, summary="Planning (feed)", uid="same", calendar=2)
    db = make_calendar(tmp_path / "c.db", [live, copy], calendars=HOLIDAYS, stores=[{"id": 1}])
    with Store() as store:
        first = run_calendar(store, db, now, model=FakeModel(keep()))
        assert [i["source_key"] for i in store.kept_items()] == ["same"]
        assert "same" in store.get_pointer("calendar") and first.counters["calendar.forgotten"] == 0
        db.unlink()
        make_calendar(db, [copy], calendars=HOLIDAYS, stores=[{"id": 1}])   # live copy missing
        second = run_calendar(store, db, now + DAY)
        assert [i["source_key"] for i in store.kept_items()] == ["same"]
        assert second.counters["calendar.forgotten"] == 0
    # Without the memory (a first run on such a night) the bare key would be reported:
    assert gone(db, now + DAY) == ["same"]


def run_calendar(store, db, now, include_subscribed=False, model=None):
    from hearth import pipeline
    from test_triage import FakeModel
    src = calendar.CalendarSource(config.SourceConfig(days=30, days_ahead=60,
                                                      include_subscribed=include_subscribed),
                                  path=db, now=now)
    return pipeline.ingest(config.load(), store, model or FakeModel(),
                           source_map={"calendar": src})


def test_an_empty_or_rebuilding_calendar_forgets_nothing(tmp_path, now):
    """The reviewers' cases: a night with no events at all (an iCloud sign-out, a resync), and
    one where the occurrence cache is being rebuilt, must not remove anything."""
    from hearth.store import Store
    from test_triage import FakeModel, keep
    events = [timed(1, now - 28 * DAY, summary="Old"), timed(2, now + 5 * DAY, summary="Dentist"),
              timed(3, now - 100 * DAY, summary="Standup", recurring=1)]
    cache = [occurrence(3, now - d * DAY) for d in range(0, 30, 7)] + [occurrence(2, now + 5 * DAY)]
    db = make_calendar(tmp_path / "c.db", events, cache=cache)
    with Store() as store:
        run_calendar(store, db, now, model=FakeModel(*[keep()] * 3))
        assert len(store.kept_items()) == 3
        db.unlink()
        make_calendar(db, [])                                        # nothing there tonight
        run_calendar(store, db, now + DAY)
        db.unlink()
        make_calendar(db, events)                                    # cache being rebuilt
        run_calendar(store, db, now + 2 * DAY)
        assert len(store.kept_items()) == 3


def test_skipping_holidays_and_cancelling_remove_them_from_hearth(tmp_path, now):
    from hearth.store import Store
    from test_triage import FakeModel, keep
    events = [timed(1, now + DAY, summary="Dentist"), timed(2, now + 2 * DAY, summary="Lunch"),
              timed(3, now + DAY, summary="Diwali", calendar=2),
              timed(4, now - 20 * DAY, summary="Last month's holiday", calendar=2)]
    db = make_calendar(tmp_path / "c.db", events, calendars=HOLIDAYS, stores=[{"id": 1}])
    with Store() as store:
        run_calendar(store, db, now, include_subscribed=True, model=FakeModel(*[keep()] * 4))
        assert len(store.kept_items()) == 4
        db.unlink()
        events[1]["status"] = 3                                      # Lunch cancelled
        make_calendar(db, events, calendars=HOLIDAYS, stores=[{"id": 1}])
        later = now + 60 * DAY                                       # the old holiday is history
        result = run_calendar(store, db, later)
        assert [i["source_key"] for i in store.kept_items()] == ["uid-1"]
        assert result.counters["calendar.forgotten"] == 3


# --- people ---------------------------------------------------------------------------------

def test_people_fall_back_to_addresses_and_are_capped(tmp_path, now):
    db = make_calendar(
        tmp_path / "c.db", [timed(1, now + DAY)],
        calendars=[{"id": 1, "title": "Work", "self_email": None}],
        identities=[{"id": 1, "name": None, "address": "mailto:carol@example.com"},
                    {"id": 2, "name": "  Dan \n Brown ", "address": None}],
        people=[{"id": 1, "owner": 1, "identity": 1},
                {"id": 2, "owner": 1, "identity": 2},
                {"id": 3, "owner": 1},                                        # nothing to show
                *({"id": 10 + n, "owner": 1, "email": f"p{n}@example.com"} for n in range(25))])
    [item] = read(db, now)
    [line] = [l for l in item.text.splitlines() if l.startswith("With:")]
    names = line.removeprefix("With: ").split(", ")
    assert names[:3] == ["carol@example.com", "Dan Brown", "p0@example.com"]
    assert len(names) == 21 and names[-1] == "and 7 more"


# --- schema problems & empty databases ------------------------------------------------------

def test_missing_database(tmp_path, now):
    src = calendar.CalendarSource(config.SourceConfig(), path=tmp_path / "nope.db", now=now)
    assert src.status() == sources.NOT_FOUND
    with pytest.raises(sources.SourceUnavailable) as e:
        src.read(None)
    assert e.value.status == sources.NOT_FOUND


def test_default_path_is_under_home(hearth_home):
    src = calendar.CalendarSource(config.SourceConfig())
    assert src.path == hearth_home / calendar.DB
    assert src.name == "calendar" and src.status() == sources.NOT_FOUND


@pytest.mark.parametrize("script", [
    "CREATE TABLE Other (x)",
    "CREATE TABLE CalendarItem (summary TEXT, end_date REAL)",
    "CREATE TABLE CalendarItem (start_date REAL, end_date REAL)",
])
def test_unsupported_schema(tmp_path, now, script):
    db = tmp_path / "c.db"
    conn = sqlite3.connect(db)
    conn.executescript(script)
    conn.close()
    with pytest.raises(sources.SourceUnavailable) as e:
        read(db, now)
    assert e.value.status == "unsupported Calendar database"


def test_not_a_database(tmp_path, now):
    db = tmp_path / "c.db"
    db.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(sources.SourceUnavailable) as e:
        read(db, now)
    assert e.value.status == "unsupported Calendar database"


def test_empty_database(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", calendars=[], stores=[])
    batch = calendar.CalendarSource(config.SourceConfig(), path=db, now=now).read(None)
    assert batch.items == [] and batch.cursor is None


def test_minimal_schema_still_reads(tmp_path, now):
    db = tmp_path / "c.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE CalendarItem (summary TEXT, start_date REAL, end_date REAL)")
    conn.execute("INSERT INTO CalendarItem VALUES ('Dentist', ?, ?)",
                 (apple(local(2026, 9, 21, 8)), apple(local(2026, 9, 21, 9))))
    conn.execute("INSERT INTO CalendarItem VALUES ('Too far', ?, ?)",
                 (apple(now + 200 * DAY), apple(now + 200 * DAY)))
    conn.commit()
    conn.close()
    [item] = read(db, now)
    assert item.key == "1" and item.title == "Dentist"
    assert item.text == "When: Mon 21 Sep 2026, 08:00–09:00\nStatus: upcoming"
    assert item.meta == {"when": "upcoming", "calendar": ""}


# --- text, keys and limits ------------------------------------------------------------------

def test_unicode_and_long_notes(tmp_path, now):
    db = make_calendar(
        tmp_path / "c.db",
        [timed(1, now + DAY, summary="Réunion 🎉 会议\nsecond line", notes="ü" * 5000)],
        calendars=[{"id": 1, "title": "Café ☕"}],
        identities=[{"id": 1, "name": "Zoë Ğ", "address": "mailto:zoe@example.com"}],
        people=[{"id": 1, "owner": 1, "identity": 1}])
    [item] = read(db, now)
    assert item.title == "Réunion 🎉 会议"
    assert "Calendar: Café ☕" in item.text and "With: Zoë Ğ" in item.text
    notes = item.text.split("Notes: ", 1)[1]
    assert notes.endswith("[…truncated]") and len(notes) < calendar.NOTES_CHARS + 20


def test_keys_are_stable_and_unique(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [
        timed(1, now + DAY, uid=None),
        timed(2, now + DAY, uid="  "),
        timed(3, now + 2 * DAY, uid="dup"),
        timed(4, now + 3 * DAY, uid="dup", calendar=3),
    ], calendars=[{"id": 1, "title": "Work"}, {"id": 3, "title": "Shared"}])
    first = [(i.key, i.content_hash) for i in read(db, now)]
    again = [(i.key, i.content_hash) for i in read(db, now)]
    assert first == again
    assert sorted(k for k, _ in first) == ["1", "2", "dup", "dup#4"]


def test_large_id_lists_are_chunked(tmp_path, now, monkeypatch):
    monkeypatch.setattr(calendar, "CHUNK", 2)
    events, cache, people, rules = [], [], [], []
    for n in range(1, 6):
        master, moved = n, 100 + n
        events.append(timed(master, local(2025, 1, 6, 10), uid=f"S{n}", recurring=1))
        events.append(timed(moved, now + n * DAY, uid=f"S{n}", orig=master,
                            orig_date=apple(now + n * DAY)))
        cache += [occurrence(master, local(2025, 1, 6, 10)), occurrence(moved, now + n * DAY)]
        people.append({"id": n, "owner": master, "email": f"p{n}@example.com"})
        rules.append({"owner": master, "frequency": 2})
    db = make_calendar(tmp_path / "c.db", events, cache=cache, people=people,
                       recurrences=rules)
    items = by_key(read(db, now))
    assert set(items) == {f"S{n}" for n in range(1, 6)}
    for n in range(1, 6):
        assert f"With: p{n}@example.com" in items[f"S{n}"].text
        assert items[f"S{n}"].text.splitlines()[0].startswith("Repeats: weekly on")


def test_cap_keeps_events_nearest_now(tmp_path, now, monkeypatch):
    monkeypatch.setattr(calendar, "MAX_EVENTS", 2)
    db = make_calendar(tmp_path / "c.db", [
        timed(1, now + DAY), timed(2, now - 2 * DAY), timed(3, now + 10 * DAY),
        timed(4, now - 20 * DAY)])
    assert [i.key for i in read(db, now)] == ["uid-2", "uid-1"]


def test_reads_a_copy_and_never_changes_the_database(tmp_path, now):
    db = make_calendar(tmp_path / "c.db", [timed(1, now + DAY)])
    before = db.read_bytes()
    read(db, now)
    assert db.read_bytes() == before


# --- review fixes ---------------------------------------------------------------------------

def test_invalid_utf8_row_neither_breaks_the_source_nor_leaks(tmp_path, now):
    """Review: an undecodable description used to disable the source and put the row's text
    (e.g. a dial-in passcode) into the error message and the run log."""
    start = local(2026, 9, 22, 14, 0)
    db = make_calendar(tmp_path / "Calendar.sqlitedb",
                       [timed(1, start, summary="Standup"), timed(2, start + DAY, summary="Retro")],
                       cache=[occurrence(1, start), occurrence(2, start + DAY)])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE CalendarItem SET description = CAST('passcode 918273 ' || X'FF' AS TEXT) "
                 "WHERE ROWID = 1")
    conn.commit()
    conn.close()
    items = by_key(read(db, now))
    assert set(items) == {"uid-1", "uid-2"}
    assert "passcode 918273" in items["uid-1"].text            # readable, just with U+FFFD
    assert "�" in items["uid-1"].text


def test_duplicate_uid_keys_do_not_depend_on_the_window(tmp_path):
    """Review: the '#rowid' suffix used to follow whichever copy was in the window."""
    t0 = local(2026, 9, 18, 12)
    db = make_calendar(tmp_path / "Calendar.sqlitedb",
                       [timed(1, t0 - 20 * DAY, summary="Kickoff", uid="U"),
                        timed(2, t0 + 5 * DAY, summary="Follow-up", uid="U")],
                       cache=[occurrence(1, t0 - 20 * DAY), occurrence(2, t0 + 5 * DAY)])
    early = {i.title: i.key for i in read(db, t0)}
    later = {i.title: i.key for i in read(db, t0 + 15 * DAY)}
    assert early == {"Kickoff": "U", "Follow-up": "U#2"}
    assert later == {"Follow-up": "U#2"}                        # same key after the window moved


def test_corrupt_dates_skip_only_that_event(tmp_path, now):
    start = local(2026, 9, 22, 14, 0)
    db = make_calendar(tmp_path / "Calendar.sqlitedb",
                       [timed(1, start, summary="Good"),
                        {"id": 2, "summary": "Broken", "start": float("inf"), "end": 1e300}])
    assert [i.title for i in read(db, now)] == ["Good"]


@pytest.mark.parametrize("title, address, shown", [
    ("Nopa", "Nopa, 560 Divisadero St", "Nopa, 560 Divisadero St"),
    ("Blue Room", "1 Main St", "Blue Room, 1 Main St"),
    ("Main", "1 Main St", "Main, 1 Main St"),              # a substring is not a duplicate
    ("Café", "Café", "Café"),
])
def test_location_title_dropped_only_when_it_duplicates_the_address(title, address, shown):
    assert calendar._where(title, address) == shown


def test_multi_line_summary_keeps_its_details(tmp_path, now):
    start = local(2026, 9, 22, 14, 0)
    db = make_calendar(tmp_path / "Calendar.sqlitedb",
                       [timed(1, start, summary="Board meeting\nBring the signed contract")],
                       cache=[occurrence(1, start)])
    [item] = read(db, now)
    assert item.title == "Board meeting"
    assert "Details: Bring the signed contract" in item.text


def test_single_events_say_whether_they_already_happened(tmp_path, now):
    past, future = local(2026, 9, 10, 9), local(2026, 9, 25, 9)
    db = make_calendar(tmp_path / "Calendar.sqlitedb",
                       [timed(1, past, summary="Dentist"), timed(2, future, summary="Flight")],
                       cache=[occurrence(1, past), occurrence(2, future)])
    items = {i.title: i for i in read(db, now)}
    assert "Status: already happened" in items["Dentist"].text
    assert "Status: upcoming" in items["Flight"].text
