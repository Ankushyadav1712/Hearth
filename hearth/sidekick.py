"""Finding what Hearth already knows.

The nightly run has already read, judged and filed everything; this only spends that work. No
model is consulted, nothing is fetched, and nothing about a search is written down — not the
words, not that one happened. It reads three things:

  * the cards waiting for you (their title and why),
  * the knowledge base (a note's name and overview from the store, its body from disk),
  * the items that were kept (title and summary, junk left out).

Ranking is fixed and explainable rather than clever, because a search you can't predict is one
you stop trusting: the whole phrase in a name beats the phrase in a body, which beats every word
in a name, then every word in a body, then any word at all. The more recent of two equals wins.
"""

from __future__ import annotations

import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import config
from .actions import clean_text
from .store import Store

MAX_BODY = 256 * 1024          # of a note read for matching: enough for any real note
SNIPPET = 160
BEFORE = 40                    # characters of lead-in shown before the match
PER_KIND = 10

# What a match is worth. The order is the promise; the numbers only keep it.
PHRASE_IN_NAME = 5
PHRASE_IN_BODY = 4
WORDS_IN_NAME = 3
WORDS_IN_BODY = 2
ANY_WORD = 1


def fold(text: str) -> str:
    """Text as searching sees it: case and accents removed, so "Renée" answers "renee". Hidden
    characters are already gone from anything Hearth stored, and removed again here for text
    that came straight off disk."""
    plain = unicodedata.normalize("NFKD", clean_text(text or ""))
    return "".join(c for c in plain if not unicodedata.combining(c)).casefold()


def words(query: str) -> list[str]:
    """The words to look for. Punctuation separates, so "lease—deposit" is two words, and a
    one-character word is kept only if that is all there is."""
    folded = fold(query)
    found = ["".join(c for c in part if c.isalnum())
             for part in folded.replace("-", " ").replace("—", " ").split()]
    found = [w for w in found if w]
    longer = [w for w in found if len(w) > 1]
    return longer or found


@dataclass
class Hit:
    kind: str                  # card | note | item
    title: str
    where: str                 # a note's path, an item's source, a card's id
    snippet: str
    when: float                # for the tie-break, and to show
    score: int
    sensitive: bool = False

    @property
    def order(self) -> tuple:
        return (-self.score, -self.when, self.title.casefold())


def score(name: str, body: str, phrase: str, terms: list[str]) -> int:
    """How well one thing answers the search, against the already-folded phrase and words.
    0 means it doesn't."""
    return score_folded(fold(name), fold(body), phrase, terms)


def score_folded(name_f: str, body_f: str, phrase: str, terms: list[str]) -> int:
    """The same, for text already folded — which is how the note index keeps it, because
    folding every candidate on every search is most of what a search used to cost."""
    if not terms:
        return 0
    if phrase and phrase in name_f:
        return PHRASE_IN_NAME
    if phrase and phrase in body_f:
        return PHRASE_IN_BODY
    if all(w in name_f for w in terms):
        return WORDS_IN_NAME
    if all(w in body_f for w in terms):
        return WORDS_IN_BODY
    if any(w in name_f or w in body_f for w in terms):
        return ANY_WORD
    return 0


def snippet(body: str, terms: list[str], length: int = SNIPPET) -> str:
    """The part of the text the words are in, on one line. Falls back to the opening."""
    text = " ".join(clean_text(body or "").split())
    if not text:
        return ""
    folded = fold(text)
    at = min((folded.find(w) for w in terms if folded.find(w) >= 0), default=-1)
    if at < 0:
        return text[:length] + ("…" if len(text) > length else "")
    start = max(0, at - BEFORE)
    end = min(len(text), start + length)
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _note_body(kb_dir: Path, path: str) -> str:
    try:
        return (kb_dir / path).read_text(errors="replace")[:MAX_BODY]
    except OSError:
        return ""              # gone, unreadable, or in a folder macOS keeps from us


def _mtime(kb_dir: Path, path: str) -> float:
    try:
        return (kb_dir / path).stat().st_mtime
    except OSError:
        return 0.0


def refresh(store: Store, notes: list, kb_dir: Path) -> None:
    """Keep the copy of each note's words beside the rest of Hearth's state, so a search reads
    the index rather than the whole knowledge base. A note is re-read only when the file has
    changed — which is how an edit made in Obsidian is noticed."""
    try:
        known = {row["path"]: (row["mtime"] or 0.0) for row in store.conn.execute(
            "SELECT path, mtime FROM note_search")}
    except sqlite3.OperationalError:
        return                 # no index here: searching reads the notes instead, as it did
    stale, gone = [], set(known) - {row["path"] for row in notes}
    for row in notes:
        path = row["path"]
        when = _mtime(kb_dir, path)
        if path not in known or abs(known[path] - when) > 0.001:
            stale.append((path, when, row["name"] or path,
                          f"{row['overview'] or ''}\n{_note_body(kb_dir, path)}"))
    if not stale and not gone:
        return
    with store.tx() as conn:
        for path in gone:
            conn.execute("DELETE FROM note_search WHERE path = ?", (path,))
        for path, when, name, body in stale:
            conn.execute("DELETE FROM note_search WHERE path = ?", (path,))
            conn.execute(
                "INSERT INTO note_search (path, mtime, name, body, folded_name, folded_body) "
                "VALUES (?,?,?,?,?,?)", (path, when, name, body, fold(name), fold(body)))


def shortlist(store: Store, terms: list[str]) -> dict[str, tuple[str, str]]:
    """The notes worth ranking: the ones whose words include any of these. Everything the
    ranking then does is unchanged — this only saves reading the rest."""
    query = " OR ".join(f'"{w}"*' for w in terms)
    try:
        rows = store.conn.execute(
            "SELECT path, name, body, folded_name, folded_body FROM note_search "
            "WHERE note_search MATCH ?", (query,)).fetchall()
    except sqlite3.OperationalError:
        return {}              # a query the index can't parse: fall back to reading the notes
    return {r["path"]: (r["name"], r["body"], r["folded_name"], r["folded_body"]) for r in rows}


def search(store: Store, query: str, kb_dir: Path | None = None,
           limit: int = PER_KIND, now: float | None = None) -> dict[str, list[Hit]]:
    """What Hearth knows about `query`, by kind, best first."""
    terms = words(query)
    phrase = fold(query).strip()             # folded once, not once per note
    now = time.time() if now is None else now
    kb_dir = kb_dir if kb_dir is not None else config.load().kb_dir
    found: dict[str, list[Hit]] = {"card": [], "note": [], "item": []}
    texts: dict[tuple, str] = {}       # kept aside: only the results shown need a snippet
    if not terms:
        return found

    for row in store.conn.execute(
            "SELECT id, title, why, created_at FROM cards WHERE status = 'pending'"):
        s = score(row["title"] or "", row["why"] or "", phrase, terms)
        if s:
            found["card"].append(Hit("card", clean_text(row["title"] or ""), str(row["id"]),
                                     "", row["created_at"] or 0.0, s))
            texts[("card", str(row["id"]))] = row["why"] or ""

    notes = store.conn.execute(
        "SELECT path, name, overview, updated_at FROM kb_notes WHERE deleted = 0").fetchall()
    refresh(store, notes, kb_dir)
    indexed = shortlist(store, terms)
    for row in notes:
        if row["path"] in indexed:
            name, text, name_f, text_f = indexed[row["path"]]
        else:
            if indexed:
                continue       # the index has this note and it holds none of these words
            name = row["name"] or row["path"]
            text = f"{row['overview'] or ''}\n{_note_body(kb_dir, row['path'])}"
            name_f, text_f = fold(name), fold(text)
        s = score_folded(name_f or fold(row["path"]), text_f, phrase, terms)
        if s:
            found["note"].append(Hit("note", clean_text(name or row["path"]), row["path"],
                                     "", row["updated_at"] or 0.0, s))
            texts[("note", row["path"])] = text

    for row in store.conn.execute(
            "SELECT title, summary, source, ts, verdict FROM items WHERE verdict != 'junk'"):
        s = score(row["title"] or "", row["summary"] or "", phrase, terms)
        if s:
            found["item"].append(Hit("item", clean_text(row["title"] or ""), row["source"],
                                     "", row["ts"] or 0.0, s,
                                     sensitive=row["verdict"] == "sensitive"))
            texts[(row["title"] or "", row["source"])] = row["summary"] or ""

    shown = {kind: sorted(hits, key=lambda h: h.order)[:limit] for kind, hits in found.items()}
    for kind, hits in shown.items():
        for hit in hits:
            key = (hit.title, hit.where) if kind == "item" else (kind, hit.where)
            hit.snippet = snippet(texts.get(key, ""), terms)
    return shown
