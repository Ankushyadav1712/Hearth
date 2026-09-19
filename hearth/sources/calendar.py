"""Apple Calendar source (Calendar.sqlitedb).

Events come from CalendarItem. The dates an event falls on come from OccurrenceCache, the table
Calendar keeps with every occurrence of every event (recurring series already expanded, moved
and deleted occurrences already applied). An event the cache has no rows for at all falls back
to its own start and end dates. Hidden, cancelled and to-do (task) rows are skipped.

The window runs `days` back and `days_ahead` forward from now, and is re-read in full every run
(the pipeline skips items whose text hasn't changed). A one-off event becomes one item. A
recurring series becomes ONE item listing its dates in the window, so a daily stand-up doesn't
turn into ninety items; an occurrence that was moved or edited is shown as part of its series.

Times: an event with a time zone is stored as an absolute time. All-day events are "floating":
stored as the wall-clock time read as if it were UTC, so midnight on the 20th means midnight on
the 20th wherever the user is. The cache stores floating times already turned into local time.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from .base import (Batch, Item, Source, SourceUnavailable, apple_time, clip, probe, sane_ts,
                   to_apple_time)
from .sqlite_copy import columns, open_copy

DB = "Library/Group Containers/group.com.apple.calendar/Calendar.sqlitedb"
DAY = 86400
TABLES = ("CalendarItem", "Calendar", "Store", "Location", "Participant", "Identity",
          "Recurrence", "OccurrenceCache")
REQUIRED = {"summary", "start_date", "end_date"}
EVENT = 2                  # CalendarItem.entity_type; 3 is a to-do (task)
SUBSCRIBED_STORE = 4       # Store.type of the account that holds subscribed calendars
CANCELLED = 3              # CalendarItem.status
ORGANIZER = 8              # Participant.entity_type; 7 is an attendee
FLOATING = "_float"        # the time zone of floating (all-day) events
# Recurrence.frequency → (adjective, unit)
FREQUENCIES = {1: ("daily", "day"), 2: ("weekly", "week"), 3: ("monthly", "month"),
               4: ("yearly", "year")}
MAX_EVENTS = 1000          # items per run, nearest to now first
MAX_SHARED = 5000          # UIDs remembered as shared by more than one event (see gone_keys)
MAX_PEOPLE = 20
NOTES_CHARS = 2000
CHUNK = 500                # ids per "IN (...)" query, well under SQLite's variable limit


@dataclass(frozen=True)
class Occurrence:
    start: float               # Unix seconds
    end: float
    all_day: bool


def _sane(*values) -> bool:
    return all(v is not None and math.isfinite(v) and sane_ts(v) for v in values)


def floating_to_local(unix: float) -> float:
    """A floating time (a wall-clock time stored as if it were UTC) → when that wall-clock time
    happens in the local time zone."""
    try:
        return datetime.fromtimestamp(unix, timezone.utc).replace(tzinfo=None).timestamp()
    except (OverflowError, OSError, ValueError):
        return unix


def _day(ts: float) -> str:
    return time.strftime("%a %d %b %Y", time.localtime(ts))


def _clock(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def when(o: Occurrence) -> str:
    """Local, all-day aware: "Sat 20 Sep 2026, 14:00–15:00", "Sat 20 Sep 2026 (all day)"."""
    first = _day(o.start)
    if o.all_day:
        last = _day(max(o.start, o.end - 1))   # all-day ends are 23:59:59 or next midnight
        return f"{first} (all day)" if last == first else f"{first} – {last} (all day)"
    start = f"{first}, {_clock(o.start)}"
    if o.end <= o.start:
        return start
    if _day(o.end) == first:
        return f"{start}–{_clock(o.end)}"
    return f"{start} – {_day(o.end)}, {_clock(o.end)}"


def rule_text(frequency, interval) -> str:
    names = FREQUENCIES.get(frequency)
    if not names:
        return ""
    adjective, unit = names
    n = interval if isinstance(interval, int) and interval > 1 else 1
    return adjective if n == 1 else f"every {n} {unit}s"


def pattern(occs: list[Occurrence], rule) -> str:
    """How a series repeats, in words that don't change from one day to the next:
    "weekly on Mon, Wed, 09:00–09:30". (Listing the next dates instead would change the text,
    and so re-read the series, every day.)"""
    how = rule_text(*rule) if rule else ""
    days = sorted({time.localtime(o.start).tm_wday for o in occs})
    if len(days) == 7:
        on = "daily" if how in ("", "daily") else f"{how}, every day"
    else:
        names = ", ".join(WEEKDAYS[d] for d in days)
        on = f"{how} on {names}" if how else f"on {names}"
    first = occs[0]
    if first.all_day:
        clock = "all day"
    elif first.end > first.start and _day(first.end) == _day(first.start):
        clock = f"{_clock(first.start)}–{_clock(first.end)}"
    else:
        clock = _clock(first.start)
    return f"{on}, {clock}"


def _pick(occs: list[Occurrence], now: float) -> tuple[Occurrence, bool]:
    """The next occurrence that isn't over yet, else the latest one; and whether it's upcoming."""
    upcoming = [o for o in occs if o.end >= now]
    return (upcoming[0], True) if upcoming else (occs[-1], False)


def _lines(value) -> str:
    return ", ".join(line.strip() for line in str(value or "").splitlines() if line.strip())


def _where(place, address) -> str:
    parts = [p for p in (_lines(place), _lines(address)) if p]
    if len(parts) == 2:
        a, b = (p.casefold() for p in parts)
        if a == b or b.split(",")[0].strip() == a:     # "Nopa" + "Nopa, 560 Divisadero St"
            parts = [parts[1]]
        elif a.split(",")[0].strip() == b:
            parts = [parts[0]]
    return ", ".join(parts)


def _address(value) -> str:
    """An email address without the "mailto:" Calendar sometimes stores."""
    v = str(value or "").strip()
    return v[7:].strip() if v.casefold().startswith("mailto:") else v


def _people(rows: list, self_email, organizer_id) -> list[str]:
    """Display names (or emails) of everyone invited, organizer first, never the user."""
    me = _address(self_email).casefold()
    names: list[str] = []
    seen: set[str] = set()

    def is_organizer(p) -> bool:
        return p["kind"] == ORGANIZER or (organizer_id and p["pid"] == organizer_id)

    for p in sorted(rows, key=lambda p: (not is_organizer(p), p["pid"])):
        email = _address(p["email"]) or _address(p["address"])
        if p["is_self"] or (me and email.casefold() == me):
            continue
        name = " ".join(str(p["name"] or "").split()) or email
        ident = (email or name).casefold()
        if not name or ident in seen:
            continue
        seen.add(ident)
        names.append(f"{name} (organizer)" if is_organizer(p) else name)
    if len(names) > MAX_PEOPLE:
        names = names[:MAX_PEOPLE] + [f"and {len(names) - MAX_PEOPLE} more"]
    return names


class CalendarSource(Source):
    name = "calendar"

    def __init__(self, cfg: config.SourceConfig, path: Path | None = None,
                 now: float | None = None):
        self.path = path or config.home_dir() / DB
        self.days = max(0, cfg.days)
        self.days_ahead = max(0, cfg.days_ahead)
        self.include_subscribed = cfg.include_subscribed
        self._now = now

    def status(self) -> str:
        return probe(self.path)

    def read(self, cursor: str | None) -> Batch:
        now = time.time() if self._now is None else self._now
        lo, hi = now - self.days * DAY, now + self.days_ahead * DAY
        shared = _shared_from(cursor)
        with open_copy(self.path) as conn:
            try:
                reader = _Reader(conn, lo, hi, self.include_subscribed)
                items = reader.items(self.name, now)
                shared |= set(reader._uid_owners())
                gone = reader.gone_keys(shared)
            except sqlite3.DatabaseError as e:
                raise SourceUnavailable("unsupported Calendar database",
                                        type(e).__name__) from e
        if len(items) > MAX_EVENTS:
            items = sorted(items, key=lambda i: abs(i.ts - now))[:MAX_EVENTS]
        present = {i.key for i in items}
        # The cursor carries no position (every read is complete); it remembers which UIDs
        # have been shared by more than one event, for gone_keys.
        cursor_out = json.dumps({"shared": sorted(shared)[:MAX_SHARED]}) if shared else cursor
        return Batch(sorted(items, key=lambda i: (i.ts, i.key)), cursor_out,
                     gone=sorted(k for k in gone if k not in present))


class _Reader:
    """One read of one database copy. Every table and column beyond REQUIRED is optional."""

    def __init__(self, conn: sqlite3.Connection, lo: float, hi: float,
                 include_subscribed: bool = False):
        self.conn = conn
        self.lo, self.hi = lo, hi
        self.include_subscribed = include_subscribed
        self.cols = {t: columns(conn, t) for t in TABLES}
        item = self.cols["CalendarItem"]
        if not item:
            raise SourceUnavailable("unsupported Calendar database", "missing CalendarItem table")
        if not REQUIRED <= item:
            raise SourceUnavailable("unsupported Calendar database", "missing event columns")
        cache = self.cols["OccurrenceCache"]
        self.cached = {"event_id", "occurrence_date"} <= cache
        if self.cached:
            start = ("COALESCE(o.occurrence_start_date, o.occurrence_date)"
                     if "occurrence_start_date" in cache else "o.occurrence_date")
            end = (f"MAX(COALESCE(o.occurrence_end_date, {start}), {start})"
                   if "occurrence_end_date" in cache else start)
            # Rows with a next_reminder_date are to-do occurrences, not events.
            events = " AND o.next_reminder_date IS NULL" if "next_reminder_date" in cache else ""
            self.occ_cols = f"o.event_id AS id, o.occurrence_date AS date, {start} AS s, {end} AS e"
            self.occ_where = f"{start} <= ? AND {end} >= ?{events}"
            self.occ_args = [to_apple_time(hi), to_apple_time(lo)]
            self.has_rows = ("EXISTS (SELECT 1 FROM OccurrenceCache o "
                             f"WHERE o.event_id = i.ROWID{events})")

    # --- queries ----------------------------------------------------------------------------

    def _col(self, table: str, alias: str, name: str) -> str:
        return f"{alias}.{name}" if name in self.cols[table] else "NULL"

    def _events(self, extra: str, args: list) -> list[sqlite3.Row]:
        i = lambda name: self._col("CalendarItem", "i", name)  # noqa: E731
        item, cal, store, loc = (self.cols[t] for t in ("CalendarItem", "Calendar", "Store",
                                                          "Location"))
        joins, where = [], []
        calendar = self_email = place = address = "NULL"
        if "calendar_id" in item and cal:
            joins.append("LEFT JOIN Calendar c ON c.ROWID = i.calendar_id")
            calendar = self._col("Calendar", "c", "title")
            self_email = self._col("Calendar", "c", "self_identity_email")
            if "store_id" in cal and store & {"disabled", "type"}:
                joins.append("LEFT JOIN Store s ON s.ROWID = c.store_id")
                if "disabled" in store:
                    where.append("COALESCE(s.disabled, 0) = 0")  # an account turned off
            if not self.include_subscribed:
                # Subscribed calendars (holidays, sports fixtures, school terms) are published
                # by someone else and rarely say anything about the user's own plans. They have
                # a subscription URL, or live in the account that holds subscriptions.
                if "subcal_url" in cal:
                    where.append("COALESCE(c.subcal_url, '') = ''")
                if "store_id" in cal and "type" in store:
                    where.append(f"COALESCE(s.type, -1) != {SUBSCRIBED_STORE}")
        if "location_id" in item and loc:
            joins.append("LEFT JOIN Location l ON l.ROWID = i.location_id")
            place = self._col("Location", "l", "title")
            address = self._col("Location", "l", "address")
        if "hidden" in item:
            where.append("COALESCE(i.hidden, 0) = 0")
        if "status" in item:
            where.append(f"COALESCE(i.status, 0) != {CANCELLED}")
        if "entity_type" in item:
            where.append(f"COALESCE(i.entity_type, {EVENT}) = {EVENT}")
        if "phantom_master" in item:
            # A placeholder series that holds occurrences the user was invited to one by one.
            where.append("COALESCE(i.phantom_master, 0) = 0")
        where.append(f"({extra})")
        sql = f"""
            SELECT i.ROWID AS id, i.summary AS summary, {i('description')} AS notes,
                   i.start_date AS start_date, i.end_date AS end_date,
                   {i('all_day')} AS all_day, {i('start_tz')} AS tz,
                   {i('orig_item_id')} AS orig, {i('orig_date')} AS orig_date,
                   {i('has_recurrences')} AS recurring, {i('unique_identifier')} AS uid,
                   {i('url')} AS url, {i('conference_url')} AS conference_url,
                   {i('organizer_id')} AS organizer, {calendar} AS calendar,
                   {self_email} AS self_email, {place} AS place, {address} AS address,
                   {self.has_rows if self.cached else '0'} AS cached
            FROM CalendarItem i {' '.join(joins)}
            WHERE {' AND '.join(where)}
        """
        # Nothing to say without a title or notes (whitespace of any kind doesn't count).
        return [r for r in self.conn.execute(sql, args)
                if str(r["summary"] or "").strip() or str(r["notes"] or "").strip()]

    def _candidates(self) -> dict[int, sqlite3.Row]:
        """Events with an occurrence in the window, plus the series those belong to."""
        # Floating times can sit up to 14 hours from the instant they mean: pad, filter later.
        fallback = ("i.start_date <= ? AND "
                    "MAX(COALESCE(i.end_date, i.start_date), i.start_date) >= ?")
        args: list = [to_apple_time(self.hi) + DAY, to_apple_time(self.lo) - DAY]
        if self.cached:
            extra = (f"i.ROWID IN (SELECT o.event_id FROM OccurrenceCache o "
                     f"WHERE {self.occ_where}) OR (NOT {self.has_rows} AND {fallback})")
            args = self.occ_args + args
        else:
            extra = fallback
        rows = {r["id"]: r for r in self._events(extra, args)}
        masters = sorted({r["orig"] for r in rows.values()
                          if isinstance(r["orig"], int) and r["orig"] and r["orig"] not in rows})
        for marks, part in _chunks(masters):
            rows.update((r["id"], r) for r in self._events(f"i.ROWID IN ({marks})", part))
        return rows

    def _cache(self) -> dict[int, list[tuple[float, float]]]:
        """Occurrences in the window by event, one per occurrence date."""
        if not self.cached:
            return {}
        merged: dict[int, dict] = {}
        sql = f"SELECT {self.occ_cols} FROM OccurrenceCache o WHERE {self.occ_where}"
        for r in self.conn.execute(sql, self.occ_args):
            s, e = apple_time(r["s"]), apple_time(r["e"])
            if s is None or not _sane(s):
                continue
            e = s if e is None or not _sane(e) else max(s, e)
            spans = merged.setdefault(r["id"], {})
            old = spans.get(r["date"])
            spans[r["date"]] = (s, e) if old is None else (min(old[0], s), max(old[1], e))
        return {k: list(v.values()) for k, v in merged.items()}

    def _rules(self, ids: list[int]) -> dict[int, tuple]:
        rec = self.cols["Recurrence"]
        if not {"owner_id", "frequency"} <= rec:
            return {}
        interval = "r.interval" if "interval" in rec else "1"
        rules: dict[int, tuple] = {}
        for marks, part in _chunks(ids):
            for owner, frequency, every in self.conn.execute(
                    f"SELECT r.owner_id, r.frequency, {interval} FROM Recurrence r "
                    f"WHERE r.owner_id IN ({marks}) ORDER BY r.ROWID", part):
                rules.setdefault(owner, (frequency, every))
        return rules

    def _participants(self, ids: list[int]) -> dict[int, list]:
        part = self.cols["Participant"]
        if "owner_id" not in part:
            return {}
        p = lambda name: self._col("Participant", "p", name)  # noqa: E731
        join, name, address = "", "NULL", "NULL"
        if "identity_id" in part and self.cols["Identity"]:
            join = "LEFT JOIN Identity d ON d.ROWID = p.identity_id"
            name = self._col("Identity", "d", "display_name")
            address = self._col("Identity", "d", "address")
        people: dict[int, list] = {}
        for marks, part in _chunks(ids):
            for r in self.conn.execute(f"""
                    SELECT p.owner_id AS owner, p.ROWID AS pid, {p('email')} AS email,
                           {p('is_self')} AS is_self, {p('entity_type')} AS kind,
                           {name} AS name, {address} AS address
                    FROM Participant p {join}
                    WHERE p.owner_id IN ({marks})""", part):
                people.setdefault(r["owner"], []).append(r)
        return people

    # --- items ------------------------------------------------------------------------------

    def _occurrences(self, r, cache: dict) -> list[Occurrence]:
        all_day = bool(r["all_day"])
        if r["cached"]:
            spans = cache.get(r["id"], [])
        else:
            start, end = apple_time(r["start_date"]), apple_time(r["end_date"])
            if start is None or not _sane(start):
                return []
            end = start if end is None or not _sane(end) else max(start, end)
            if r["tz"] == FLOATING or (r["tz"] is None and all_day):
                start, end = floating_to_local(start), floating_to_local(end)
            spans = [(start, end)] if start <= self.hi and end >= self.lo else []
        return [Occurrence(s, e, all_day) for s, e in spans]

    def items(self, source: str, now: float) -> list[Item]:
        rows = self._candidates()
        cache = self._cache()
        groups: dict[int, list] = {}
        for r in sorted(rows.values(), key=lambda r: r["id"]):
            root = r["orig"] if r["orig"] in rows and r["orig"] != r["id"] else r["id"]
            groups.setdefault(root, []).append(r)
        roots = sorted(groups)
        rules = self._rules(roots)
        people = self._participants(roots)

        owners = self._uid_owners()
        items: list[Item] = []
        used: set[str] = set()
        for root_id in roots:
            root = rows[root_id]
            try:
                occs = sorted({o for m in groups[root_id] for o in self._occurrences(m, cache)},
                              key=lambda o: (o.start, o.end))
                if not occs:
                    continue
                rule = rules.get(root_id)
                series = bool(root["recurring"]) or rule is not None or len(occs) > 1
                key = _key(root)
                # The same event in two calendars: the lowest ROWID in the whole database keeps
                # the bare UID, so a key never depends on which rows fall in this run's window.
                owner = owners.get(str(root["uid"] or "").strip())
                if (owner is not None and owner != root_id) or key in used:
                    key = f"{key}#{root_id}"
                used.add(key)
                items.append(_item(source, key, root, occs, series, rule,
                                   people.get(root_id, []), now))
            except (OverflowError, ValueError, OSError):
                continue                     # one corrupt event must not hide the others
        return items

    def gone_keys(self, shared: set[str] = frozenset()) -> set[str]:
        """Keys of events Calendar itself says are gone, at any date: cancelled ones, and those
        in subscribed calendars when those are skipped. An event deleted outright leaves no row
        to say so and simply stays in Hearth, which is safer than guessing from what a read
        didn't return.

        A key is only reported when it can't belong to another event. Events without a UID
        (keyed by row number, which a resync can reuse) are never reported. A UID ever shared
        by more than one event (`shared`, remembered across runs) is never reported bare: the
        live copy may be missing tonight (an account resyncing), and then the cancelled or
        subscribed copy would take over its bare key.
        """
        item, cal, store = (self.cols[t] for t in ("CalendarItem", "Calendar", "Store"))
        reasons, joins = [], []
        if "status" in item:
            reasons.append(f"COALESCE(i.status, 0) = {CANCELLED}")
        if not self.include_subscribed and "calendar_id" in item and cal:
            joins.append("LEFT JOIN Calendar c ON c.ROWID = i.calendar_id")
            if "subcal_url" in cal:
                reasons.append("COALESCE(c.subcal_url, '') != ''")
            if "store_id" in cal and "type" in store:
                joins.append("LEFT JOIN Store s ON s.ROWID = c.store_id")
                reasons.append(f"COALESCE(s.type, -1) = {SUBSCRIBED_STORE}")
        if not reasons:
            return set()
        if "unique_identifier" not in item:
            return set()
        owners = self._uid_owners()
        keys = set()

        def report(row, key: str) -> None:
            uid = str(row["uid"] or "").strip()
            owner = owners.get(uid)
            if owner is not None and owner != row["id"]:
                keys.add(f"{key}#{row['id']}")
            elif uid not in shared:
                keys.add(key)

        where = f"TRIM(COALESCE(i.unique_identifier, '')) != '' AND ({' OR '.join(reasons)})"
        top = "COALESCE(i.orig_item_id, 0) = 0" if "orig_item_id" in item else "1"
        for row in self.conn.execute(
                f"SELECT i.ROWID AS id, i.unique_identifier AS uid FROM CalendarItem i "
                f"{' '.join(joins)} WHERE {top} AND {where}"):
            report(row, str(row["uid"]).strip())

        # A moved or single-instance occurrence shown on its own (its series is a placeholder,
        # hidden, cancelled or missing) is keyed "uid:original date" by items().
        if {"orig_item_id", "orig_date"} <= item:
            m = lambda name: self._col("CalendarItem", "m", name)  # noqa: E731
            unreadable = (f"m.ROWID IS NULL OR COALESCE({m('phantom_master')}, 0) = 1 OR "
                          f"COALESCE({m('hidden')}, 0) = 1 OR COALESCE({m('status')}, 0) = "
                          f"{CANCELLED}")
            for row in self.conn.execute(
                    f"SELECT i.ROWID AS id, i.unique_identifier AS uid, i.orig_date AS od "
                    f"FROM CalendarItem i {' '.join(joins)} "
                    f"LEFT JOIN CalendarItem m ON m.ROWID = i.orig_item_id "
                    f"WHERE COALESCE(i.orig_item_id, 0) != 0 AND {where} AND ({unreadable})"):
                try:
                    report(row, f"{str(row['uid']).strip()}:{int(row['od'])}")
                except (TypeError, ValueError, OverflowError):
                    continue                 # no usable original date: its key isn't stable
        return keys

    def _uid_owners(self) -> dict[str, int]:
        """For UIDs used by more than one top-level event, the lowest ROWID using it."""
        cols = self.cols["CalendarItem"]
        if "unique_identifier" not in cols:
            return {}
        top = "AND COALESCE(orig_item_id, 0) = 0" if "orig_item_id" in cols else ""
        return {uid: rowid for uid, rowid in self.conn.execute(
            f"SELECT TRIM(unique_identifier), MIN(ROWID) FROM CalendarItem "
            f"WHERE unique_identifier IS NOT NULL AND TRIM(unique_identifier) != '' {top} "
            f"GROUP BY TRIM(unique_identifier) HAVING COUNT(*) > 1")}


def _shared_from(cursor: str | None) -> set[str]:
    """The UIDs a previous read remembered as shared (see gone_keys)."""
    try:
        data = json.loads(cursor or "{}")
        shared = data.get("shared", []) if isinstance(data, dict) else []
        return {u for u in shared if isinstance(u, str) and u}
    except (ValueError, TypeError):
        return set()


def _chunks(ids: list[int]):
    """(placeholders, ids) pairs small enough for one "IN (...)" query."""
    for n in range(0, len(ids), CHUNK):
        part = ids[n:n + CHUNK]
        yield ",".join("?" * len(part)), part


def _key(root) -> str:
    """The iCalendar UID survives re-syncs that renumber rows; a moved occurrence shown on its
    own (its series is hidden or a placeholder) shares the UID, so it adds the original date."""
    uid = str(root["uid"] or "").strip() or str(root["id"])
    if not root["orig"]:
        return uid
    try:
        return f"{uid}:{int(root['orig_date'])}"
    except (TypeError, ValueError):
        return f"{uid}:{root['id']}"


def _item(source: str, key: str, root, occs: list[Occurrence], series: bool, rule,
          people_rows: list, now: float) -> Item:
    summary = str(root["summary"] or "").strip()
    first, _, rest = summary.partition("\n")
    title = first.strip()[:120] or "Untitled event"
    chosen, upcoming = _pick(occs, now)
    lines = []
    if series:
        # The pattern, not the next dates: the next occurrence travels in ts instead, which
        # the pipeline refreshes without re-reading unchanged text.
        lines.append(f"Repeats: {pattern(occs, rule)}")
    else:
        lines.append(f"When: {when(chosen)}")
        # Saying upcoming/past in the text re-reads the event once after it happens.
        lines.append(f"Status: {'upcoming' if upcoming else 'already happened'}")
    if rest.strip():
        lines.append(f"Details: {_lines(rest)[:500]}")
    calendar = _lines(root["calendar"])
    if calendar:
        lines.append(f"Calendar: {calendar}")
    where = _where(root["place"], root["address"])
    if where:
        lines.append(f"Where: {where}")
    names = _people(people_rows, root["self_email"], root["organizer"])
    if names:
        lines.append("With: " + ", ".join(names))
    links: list[str] = []
    for value in (root["url"], root["conference_url"]):
        link = str(value or "").strip()
        if link and link not in links:
            links.append(link)
    lines.extend(f"Link: {link}" for link in links)
    notes = str(root["notes"] or "").strip()
    if notes:
        lines.append(f"Notes: {clip(notes, NOTES_CHARS)}")
    return Item(
        source=source,
        key=key,
        kind="event",
        title=title,
        text=clip("\n".join(lines)),
        ts=chosen.start,
        meta={"when": "upcoming" if upcoming else "past", "calendar": calendar},
    )
